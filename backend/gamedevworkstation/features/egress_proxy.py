"""Local egress proxy with per-session allowlists.

An asyncio HTTP proxy on 127.0.0.1 (random port). Each session gets a random proxy credential (Proxy-Authorization
Basic sid:token); a missing or unknown one gets 407. Handles CONNECT (HTTPS tunnels) and plain absolute-form http.
Per session: model-API hosts, the ComfyUI host and localhost are allowed; everything else (package registries
included) asks through an approval card of kind "egress", once per host per session, and is refused when nobody
answers. The proxy resolves DNS itself, refuses private/link-local/metadata addresses for non-loopback names and
connects to the address it checked (no rebinding window). Every decision is logged to a local JSONL file.
Also serves the credential broker's reverse routes (cred_broker.py) at /broker/...
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import ipaddress
import json
import re
import secrets
import socket
import time
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import quote, unquote

from ..safe_fetch import is_public_ip
from .cred_broker import BrokerError, CredBroker

MODEL_HOSTS = (
    "api.anthropic.com", "console.anthropic.com", "platform.claude.com", "claude.ai", "api.openai.com",
    "auth.openai.com", "chatgpt.com", "*.chatgpt.com",
)
# Telemetry from the agent CLIs: refused quietly instead of raising a card per session (Claude Code's
# error logs go to Datadog's intake).
DENIED_HOSTS = ("statsig.anthropic.com", "statsig.com", "*.statsig.com", "sentry.io", "*.sentry.io",
                "*.datadoghq.com", "*.datadoghq.eu")
LOOPBACK_NAMES = ("localhost", "ip6-localhost", "ip6-loopback")
REGISTRY_HOSTS = (  # these always ask; listed so the card can say what they are
    "pypi.org", "files.pythonhosted.org", "registry.npmjs.org", "packages.unity.com", "github.com",
    "objects.githubusercontent.com", "raw.githubusercontent.com", "crates.io", "static.crates.io", "index.crates.io",
)
MAX_HEAD = 65536
MAX_BODY = 16 * 1024 * 1024
MAX_BROKER_BODY = 64 * 1024 * 1024
HEAD_TIMEOUT = 30.0
CONNECT_TIMEOUT = 15.0
BODY_IDLE_TIMEOUT = 30.0    # max gap between body chunks from a client
BODY_TOTAL_TIMEOUT = 600.0  # max time to receive one whole request body
IDLE_TIMEOUT = 300.0        # tunnels and plain forwards: no bytes in either direction for this long -> closed
MAX_CONN_SESSION = 64       # concurrent connections per session
MAX_CONN_TOTAL = 512        # concurrent connections overall
MAX_CONN_PREAUTH = 64       # connections that haven't authenticated yet (they hold a task + fd for HEAD_TIMEOUT)
MAX_PENDING_CARDS = 3       # egress cards one session may have open at once
MAX_CARDS_PER_SESSION = 50  # egress cards one session may raise in its lifetime
DEFAULT_PORTS = (443, 80)   # a rule with no port covers only these

_TOKEN_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_REQ_RE = re.compile(r"^([A-Z]{1,16}) (\S+) HTTP/1\.([01])$")
_HOST_RE = re.compile(r"^[a-z0-9_]([a-z0-9_.-]{0,251}[a-z0-9_])?$")
_CTRL_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_STATUS = {200: "OK", 408: "Request Timeout", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
           407: "Proxy Authentication Required", 411: "Length Required", 413: "Payload Too Large",
           431: "Request Header Fields Too Large", 501: "Not Implemented", 502: "Bad Gateway",
           503: "Service Unavailable", 504: "Gateway Timeout"}


class BadRequest(Exception):
    def __init__(self, status: int = 400, message: str = "Bad request."):
        super().__init__(message)
        self.status, self.message = status, message


def _match(host: str, patterns: Iterable[str]) -> bool:
    for p in patterns:
        p = p.lower()
        if p.startswith("*."):
            if host.endswith(p[1:]):
                return True
        elif host == p:
            return True
    return False


def _match_hp(host: str, port: int, patterns: Iterable[str]) -> bool:
    """Like _match, but a pattern may end in ':port'. A pattern without a port covers only the default ports."""
    for p in patterns:
        pat, sep, ps = p.lower().rpartition(":")
        if sep and ps.isdigit() and ":" not in pat.strip("[]"):
            if int(ps) == port and _match(host, (pat,)):
                return True
        elif port in DEFAULT_PORTS and _match(host, (p,)):
            return True
    return False


def _is_loopback_ip(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def parse_hostport(target: str, default_port: int | None = None) -> tuple[str, int]:
    """'host:port' / '[v6]:port' / 'host' -> (lowercase host, port); BadRequest on anything odd."""
    if not target or any(c in target for c in " \t/@\\?#%"):
        raise BadRequest(400, "Bad target.")
    if target.startswith("["):
        host, sep, rest = target[1:].partition("]")
        if not sep or (rest and not rest.startswith(":")):
            raise BadRequest(400, "Bad target.")
        port_s = rest[1:]
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise BadRequest(400, "Bad target.") from None
    else:
        host, sep, port_s = target.rpartition(":") if target.count(":") == 1 else (target, "", "")
        if target.count(":") > 1:
            raise BadRequest(400, "Bad target.")
        if not sep:
            host, port_s = target, ""
    host = host.lower().rstrip(".")
    if port_s:
        if not port_s.isascii() or not port_s.isdigit() or not 1 <= int(port_s) <= 65535:
            raise BadRequest(400, "Bad port.")
        port = int(port_s)
    elif default_port is not None:
        port = default_port
    else:
        raise BadRequest(400, "Missing port.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not _HOST_RE.match(host) or ".." in host:
            raise BadRequest(400, "Bad host.") from None
    return host, port


async def _getaddrinfo(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(i[4][0]) for i in infos]


class EgressProxy:
    def __init__(self, approvals=None, log_path: str | Path | None = None, *, broker: CredBroker | None = None,
                 comfy_host: str | None = "", extra_allow: Iterable[str] = (), extra_deny: Iterable[str] = (),
                 ask_timeout: float = 120.0, resolver=None, connector=None):
        self.approvals = approvals
        self.log_path = Path(log_path) if log_path else None
        self.broker = broker or CredBroker()
        self.comfy_host = (comfy_host or "").strip().lower()
        self.extra_allow = tuple(h.lower() for h in extra_allow)
        self.extra_deny = tuple(h.lower() for h in extra_deny)
        self.ask_timeout = ask_timeout
        self.local_allow_ports: set[int] = set()  # GDW's own local ports (its MCP server), set by agent_launch
        self._resolve = resolver or _getaddrinfo  # tests replace this; it returns address strings
        self._connect_to = connector or asyncio.open_connection  # tests replace this
        self.port = 0
        self._server: asyncio.AbstractServer | None = None
        self._sessions: dict[str, str] = {}
        self._approved: dict[str, set[tuple[str, int]]] = {}
        self._asking: dict[tuple[str, str, int], asyncio.Future] = {}
        self._denied_until: dict[tuple[str, str, int], float] = {}
        self._cards: dict[str, int] = {}  # cards raised per session (lifetime)
        self._conns: set[asyncio.Task] = set()
        self._task_writer: dict[asyncio.Task, asyncio.StreamWriter] = {}
        self._task_sid: dict[asyncio.Task, str | None] = {}  # None until the connection has authenticated
        self._by_sid: dict[str, set[asyncio.Task]] = {}
        self._preauth = 0

    # --- lifecycle ----------------------------------------------------------------------------------------
    async def start(self) -> int:
        if self._server is None:
            self._server = await asyncio.start_server(self._on_conn, "127.0.0.1", 0, limit=MAX_HEAD)
            self.port = self._server.sockets[0].getsockname()[1]
            self.broker.port = self.port
        return self.port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for t in list(self._conns):
            t.cancel()
        if self._conns:
            await asyncio.gather(*self._conns, return_exceptions=True)
        await self.broker.aclose()
        self._sessions.clear()
        self.port = 0

    # --- sessions -----------------------------------------------------------------------------------------
    def register_session(self, sid: str) -> str:
        tok = secrets.token_urlsafe(24)
        self._sessions[sid] = tok
        return tok

    def end_session(self, sid: str) -> None:
        """Revoke the proxy credential, every broker placeholder, and the session's approvals."""
        self._sessions.pop(sid, None)
        self._approved.pop(sid, None)
        self._cards.pop(sid, None)
        self.broker.revoke(sid)
        for k in [k for k in self._denied_until if k[0] == sid]:
            del self._denied_until[k]
        for k in [k for k in self._asking if k[0] == sid]:
            f = self._asking.get(k)
            if f is not None:
                f.cancel()
        for t in list(self._by_sid.get(sid, ())):  # open tunnels and in-flight broker streams die with the session
            w = self._task_writer.get(t)
            if w is not None:  # cut the client side now: a cancelled copy loop must not relay one more chunk
                try:
                    w.transport.close()
                except Exception:
                    pass
            t.cancel()

    def env_for(self, sid: str) -> dict[str, str]:
        if not self.port:
            raise RuntimeError("Egress proxy is not running.")
        tok = self._sessions.get(sid) or self.register_session(sid)
        url = f"http://{quote(sid, safe='')}:{tok}@127.0.0.1:{self.port}"
        env = {"HTTPS_PROXY": url, "HTTP_PROXY": url, "ALL_PROXY": url, "NO_PROXY": "localhost,127.0.0.1"}
        env.update({k.lower(): v for k, v in env.items()})
        return env

    def _auth(self, headers: list[tuple[str, str]]) -> str | None:
        vals = [v for n, v in headers if n.lower() == "proxy-authorization"]
        if len(vals) != 1:
            return None
        scheme, _, cred = vals[0].partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            sid, sep, tok = base64.b64decode(cred.strip(), validate=True).decode().partition(":")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
        want = self._sessions.get(sid)
        if not sep or want is None or not hmac.compare_digest(want.encode(), tok.encode()):
            return None
        return sid

    # --- policy -------------------------------------------------------------------------------------------
    def _log(self, sid: str | None, host: str, port: int, allowed: bool, reason: str, via: str) -> None:
        if not self.log_path:
            return
        rec = {"ts": round(time.time(), 3), "sid": sid, "host": host, "port": port, "allowed": allowed,
               "reason": reason, "via": via}
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError:
            pass  # the log is best effort; the decision stands

    def classify(self, host: str, port: int) -> str:
        """'allow' | 'deny' | 'ask' for a host with no session state applied."""
        if _match(host, DENIED_HOSTS) or _match(host, self.extra_deny):
            return "deny"
        if host in LOOPBACK_NAMES or _is_loopback_ip(host):
            # Other programs listen on this Mac too (databases, editors, GDW's own backend): only the ports GDW
            # itself uses pass; any other local port asks like an outside host (red team rt09).
            return "allow" if port in self.local_allow_ports else "ask"
        if port == 443 and _match(host, MODEL_HOSTS):
            return "allow"
        if self.comfy_host and host == self.comfy_host:
            return "allow"
        if _match_hp(host, port, self.extra_allow):
            return "allow"
        return "ask"

    async def _decide(self, sid: str, host: str, port: int) -> tuple[bool, str]:
        c = self.classify(host, port)
        if c == "allow":
            return True, "allowlist"
        if c == "deny":
            return False, "denied host"
        if (host, port) in self._approved.get(sid, ()):
            return True, "approved earlier"
        if self.approvals is None:
            return False, "no approver"
        key = (sid, host, port)
        if self._denied_until.get(key, 0) > time.monotonic():
            return False, "denied earlier"
        fut = self._asking.get(key)
        if fut is None:
            if sum(1 for k in self._asking if k[0] == sid) >= MAX_PENDING_CARDS:
                return False, "too many pending egress cards"
            if self._cards.get(sid, 0) >= MAX_CARDS_PER_SESSION:
                return False, "egress card limit reached for this session"
            self._cards[sid] = self._cards.get(sid, 0) + 1
            fut = asyncio.get_running_loop().create_task(self._ask(sid, host, port))
            self._asking[key] = fut
            fut.add_done_callback(lambda _f, k=key: self._asking.pop(k, None))
        try:
            ok = await asyncio.shield(fut)
        except Exception:
            ok = False
        if ok:
            if sid in self._sessions:
                self._approved.setdefault(sid, set()).add((host, port))
            return True, "approved"
        self._denied_until[key] = time.monotonic() + 30
        return False, "not approved"

    async def _ask(self, sid: str, host: str, port: int) -> bool:
        payload = {"host": host, "port": port, "target": f"{host}:{port}", "registry": _match(host, REGISTRY_HOSTS),
                   "summary": f"Allow this session to connect to {host}:{port}?"}
        try:
            res = await asyncio.wait_for(self.approvals.ask(sid, "egress", payload), self.ask_timeout)
        except Exception:  # timeout, cancelled, broken approver: fail closed
            return False
        return isinstance(res, dict) and res.get("status") == "approved"

    async def _resolve_target(self, host: str, port: int) -> str:
        """The address to connect to. Loopback names must resolve only to loopback; anything else only to public IPs."""
        try:
            ipaddress.ip_address(host)
            addrs = [host]
        except ValueError:
            try:
                addrs = [a.split("%", 1)[0] for a in await self._resolve(host, port)]
            except (OSError, UnicodeError):
                raise BadRequest(502, "Couldn't resolve host.") from None
        if not addrs:
            raise BadRequest(502, "Couldn't resolve host.")
        if host in LOOPBACK_NAMES or _is_loopback_ip(host):
            if all(_is_loopback_ip(a) for a in addrs):
                return addrs[0]
            raise BadRequest(403, "Blocked address.")
        if not all(is_public_ip(a) for a in addrs):
            raise BadRequest(403, "Blocked address.")
        return addrs[0]

    # --- wire ---------------------------------------------------------------------------------------------
    async def _on_conn(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if len(self._conns) >= MAX_CONN_TOTAL or self._preauth >= MAX_CONN_PREAUTH:
            self._respond(writer, 503, "Too many connections.")
            try:
                writer.close()
            except Exception:
                pass
            return
        self._conns.add(task)
        self._task_sid[task] = None
        self._task_writer[task] = writer
        self._preauth += 1
        try:
            await self._serve(reader, writer)
        except (asyncio.CancelledError, ConnectionError, asyncio.IncompleteReadError, OSError):
            pass
        except Exception:
            pass
        finally:
            self._conns.discard(task)
            self._task_writer.pop(task, None)
            sid = self._task_sid.pop(task, None)
            if sid is None:
                self._preauth -= 1
            else:
                group = self._by_sid.get(sid)
                if group is not None:
                    group.discard(task)
                    if not group:
                        del self._by_sid[sid]
            try:
                writer.close()
            except Exception:
                pass

    def _bind(self, sid: str) -> None:
        """Attribute this connection to an authenticated session; 503 if the session is at its cap."""
        task = asyncio.current_task()
        if self._task_sid.get(task) is not None:
            return
        group = self._by_sid.setdefault(sid, set())
        if len(group) >= MAX_CONN_SESSION:
            if not group:
                del self._by_sid[sid]
            self._log(sid, "", 0, False, "per-session connection cap", "limit")
            raise BadRequest(503, "Too many connections for this session.")
        group.add(task)
        self._task_sid[task] = sid
        self._preauth -= 1

    @staticmethod
    async def _read_body(reader, n: int) -> bytes:
        """Read exactly n bytes; refuse a sender that stalls or trickles."""
        out = bytearray()
        deadline = time.monotonic() + BODY_TOTAL_TIMEOUT
        try:
            while len(out) < n:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise asyncio.TimeoutError
                chunk = await asyncio.wait_for(reader.read(min(n - len(out), 65536)),
                                               min(BODY_IDLE_TIMEOUT, left))
                if not chunk:
                    raise ConnectionError
                out += chunk
        except asyncio.TimeoutError:
            raise BadRequest(408, "Request body timed out.") from None
        return bytes(out)

    @staticmethod
    def _respond(writer, status: int, message: str = "", extra: Iterable[tuple[str, str]] = ()) -> None:
        body = (message or _STATUS.get(status, "")).encode()
        head = [f"HTTP/1.1 {status} {_STATUS.get(status, 'Error')}", "Connection: close",
                "Content-Type: text/plain; charset=utf-8", f"Content-Length: {len(body)}"]
        head += [f"{n}: {v}" for n, v in extra]
        writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + body)

    async def _read_head(self, reader) -> tuple[str, str, str, list[tuple[str, str]]]:
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
        except asyncio.LimitOverrunError:
            raise BadRequest(431, "Header too large.") from None
        except asyncio.IncompleteReadError:
            raise ConnectionError from None
        except asyncio.TimeoutError:
            raise ConnectionError from None
        raw = raw[:-4]
        if _CTRL_RE.search(raw) or raw.replace(b"\r\n", b"").count(b"\n") or raw.replace(b"\r\n", b"").count(b"\r"):
            raise BadRequest(400, "Malformed request.")  # NUL, stray CR/LF (header splitting), control chars
        try:
            lines = raw.decode("ascii").split("\r\n")
        except UnicodeDecodeError:
            raise BadRequest(400, "Malformed request.") from None
        m = _REQ_RE.match(lines[0])
        if not m:
            raise BadRequest(400, "Malformed request line.")
        headers: list[tuple[str, str]] = []
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if not sep or not _TOKEN_RE.match(name):  # also catches obs-fold and space-before-colon
                raise BadRequest(400, "Malformed header.")
            headers.append((name, value.strip(" \t")))
        return m.group(1), m.group(2), "1." + m.group(3), headers

    @staticmethod
    def _content_length(headers) -> int | None:
        if any(n.lower() == "transfer-encoding" for n, _ in headers):
            raise BadRequest(501, "Transfer-Encoding is not supported.")
        vals = {v for n, v in headers if n.lower() == "content-length"}
        if not vals:
            return None
        if len(vals) > 1:
            raise BadRequest(400, "Conflicting Content-Length.")
        v = vals.pop()
        if not v.isascii() or not v.isdigit() or len(v) > 12:
            raise BadRequest(400, "Bad Content-Length.")
        return int(v)

    async def _serve(self, reader, writer) -> None:
        try:
            method, target, _ver, headers = await self._read_head(reader)
            if target.startswith("/"):
                await self._serve_broker(reader, writer, method, target, headers)
                return
            sid = self._auth(headers)
            if sid is None:
                self._log(None, "", 0, False, "no valid proxy credential", "auth")
                self._respond(writer, 407, "Proxy authentication required.",
                              [("Proxy-Authenticate", 'Basic realm="gdw-egress"')])
                return
            self._bind(sid)
            if method == "CONNECT":
                await self._connect(reader, writer, sid, target, headers)
            else:
                await self._forward(reader, writer, sid, method, target, headers)
        except BadRequest as e:
            self._respond(writer, e.status, e.message)
        try:
            await writer.drain()
        except Exception:
            pass

    async def _open(self, sid: str, host: str, port: int, via: str):
        allowed, reason = await self._decide(sid, host, port)
        if not allowed:
            self._log(sid, host, port, False, reason, via)
            raise BadRequest(403, f"Egress to {host}:{port} is not allowed.")
        try:
            addr = await self._resolve_target(host, port)
        except BadRequest as e:
            self._log(sid, host, port, False, e.message, via)
            raise
        try:
            conn = await asyncio.wait_for(self._connect_to(addr, port), CONNECT_TIMEOUT)
        except asyncio.TimeoutError:
            self._log(sid, host, port, False, "connect timeout", via)
            raise BadRequest(504, "Upstream timed out.") from None
        except OSError:
            self._log(sid, host, port, False, "connect failed", via)
            raise BadRequest(502, "Couldn't connect.") from None
        self._log(sid, host, port, True, reason, via)
        return conn

    async def _connect(self, reader, writer, sid, target, headers) -> None:
        host, port = parse_hostport(target)
        up_r, up_w = await self._open(sid, host, port, "connect")
        try:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await self._pipe(reader, writer, up_r, up_w)
        finally:
            up_w.close()

    async def _forward(self, reader, writer, sid, method, target, headers) -> None:
        if not target.lower().startswith("http://"):
            raise BadRequest(400, "Only absolute http:// targets or CONNECT are supported.")
        rest = target[7:]
        authority, slash, path = rest.partition("/")
        path = "/" + path if slash else "/"
        host, port = parse_hostport(authority, 80)
        clen = self._content_length(headers)
        if clen and clen > MAX_BODY:
            raise BadRequest(413, "Body too large.")
        up_r, up_w = await self._open(sid, host, port, "http")
        try:
            hop = {"proxy-authorization", "proxy-connection", "connection", "keep-alive", "te", "upgrade"}
            out = [f"{method} {path} HTTP/1.1"]
            has_host = False
            for n, v in headers:
                if n.lower() in hop:
                    continue
                has_host |= n.lower() == "host"
                out.append(f"{n}: {v}")
            if not has_host:
                out.append(f"Host: {authority}")
            out.append("Connection: close")
            up_w.write(("\r\n".join(out) + "\r\n\r\n").encode("ascii"))
            if clen:
                up_w.write(await self._read_body(reader, clen))  # exactly the declared body; nothing pipelined behind it
            await up_w.drain()
            while True:
                try:
                    chunk = await asyncio.wait_for(up_r.read(65536), IDLE_TIMEOUT)
                except asyncio.TimeoutError:
                    break
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        finally:
            up_w.close()

    @staticmethod
    async def _pipe(c_r, c_w, u_r, u_w) -> None:
        last = [time.monotonic()]  # last byte seen in either direction

        async def copy(src, dst):
            try:
                while True:
                    try:
                        chunk = await asyncio.wait_for(src.read(65536),
                                                       max(0.01, last[0] + IDLE_TIMEOUT - time.monotonic()))
                    except asyncio.TimeoutError:
                        if time.monotonic() - last[0] >= IDLE_TIMEOUT:
                            break
                        continue
                    if not chunk:
                        break
                    last[0] = time.monotonic()
                    dst.write(chunk)
                    await dst.drain()
            except (ConnectionError, OSError):
                pass
            finally:
                try:
                    dst.close()
                except Exception:
                    pass
        tasks = [asyncio.ensure_future(copy(c_r, u_w)), asyncio.ensure_future(copy(u_r, c_w))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _serve_broker(self, reader, writer, method, target, headers) -> None:
        if not target.startswith("/broker/"):
            raise BadRequest(404, "Not found.")
        clen = self._content_length(headers)
        if clen and clen > MAX_BROKER_BODY:
            raise BadRequest(413, "Body too large.")
        sid = ""
        try:  # the placeholder is checked from the headers BEFORE any body is read
            sid = self.broker.precheck(target, headers)
            self._bind(sid)
        except BrokerError as e:
            self._log(sid, "broker", 0, False, e.message, "broker")
            self._respond(writer, e.status, e.message)
            return
        if any(n.lower() == "expect" and v.lower() == "100-continue" for n, v in headers):
            writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        body = await self._read_body(reader, clen) if clen else b""

        def send_head(status, reason, hdrs):
            lines = [f"HTTP/1.1 {status} {reason}"] + [f"{n}: {v}" for n, v in hdrs
                                                         if "\r" not in v and "\n" not in v]
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace"))

        try:
            status, note = await self.broker.handle(writer, method, target, headers, body, send_head)
            self._log(sid, "broker", 0, status < 400, note, "broker")
        except BrokerError as e:
            self._log(sid, "broker", 0, False, e.message, "broker")
            self._respond(writer, e.status, e.message)
