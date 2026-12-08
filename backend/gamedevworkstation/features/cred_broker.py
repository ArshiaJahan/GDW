"""Credential broker: agents get short-lived placeholder tokens, never the real API key.

The egress proxy serves reverse routes `http://127.0.0.1:PORT/broker/<provider>/<sid>/...`. A request is accepted only
with a live placeholder minted for that exact session and provider (`x-api-key` or `Authorization: Bearer`). The
placeholder is swapped for the real key (looked up per request, never stored here) and the request is forwarded over
TLS to the real upstream; the response is streamed back (SSE included). The real key is scrubbed from upstream
headers and error bodies, and is never put in the environment, logs or any response.
"""
from __future__ import annotations

import base64
import bisect
import functools
import hmac
import json
import zlib
import re
import secrets
import time
from collections.abc import Callable
from urllib.parse import quote, unquote

PLACEHOLDER_PREFIX = "gdw-ph-"
DEFAULT_TTL_S = 3600
MAX_TTL_S = 24 * 3600
# claude_oauth: the Claude subscription token from `claude setup-token` (Claude Code inside the sandbox, where
# its Keychain login can't be read); it goes upstream as a Bearer token instead of x-api-key.
UPSTREAMS = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com",
             "claude_oauth": "https://api.anthropic.com"}
_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding",
        "upgrade", "host", "content-length", "accept-encoding", "x-api-key", "authorization", "expect",
        "proxy-connection"}
_MAX_ERROR_BODY = 1_000_000


_MAX_CHAR_FORM = 8  # longest way _char_alt can write one character (e.g. "\\\\u0073", "&#x0073;")
_SEP = re.compile(rb"[ \t\r\n\x0b\x0c]+|\xe2\x80[\x8b-\x8d]|\xe2\x81\xa0|\xef\xbb\xbf")


def _char_alt(b: int) -> bytes:
    """Regex for one byte written literally or as %hh, \\u00hh, \\xhh, &#ddd; or &#xhh; (hex digits any case)."""
    h = b"%02x" % b
    return (b"(?:" + re.escape(bytes([b])) + b"|%" + h + rb"|\\{1,2}u00" + h + rb"|\\{1,2}x" + h
            + b"|&#0{0,2}" + str(b).encode() + b";?|&#x0{0,2}" + h + b";?)")


class _Undecodable(Exception):
    pass


def _decodable_encodings() -> set[str]:
    try:
        from httpx._decoders import SUPPORTED_DECODERS
        return set(SUPPORTED_DECODERS)
    except Exception:  # noqa: BLE001
        return {"identity", "gzip", "deflate"}


def _sniff(head: bytes) -> str | None:
    if head[:2] == b"\x1f\x8b":
        return "gzip"
    if head[:4] == b"\x28\xb5\x2f\xfd" or (head[:1] == b"\x2a" and head[2:4] == b"\x4d\x18"):  # frame / skippable
        return "zstd"
    if head[:2] in (b"\x78\x01", b"\x78\x5e", b"\x78\x9c", b"\x78\xda"):
        return "zlib"
    return None


class _Decoder:
    def __init__(self, kind: str):
        self.kind, self.fed = kind, False
        self._d = self._new()

    def _new(self):
        if self.kind in ("gzip", "zlib"):
            return zlib.decompressobj(47)  # gzip or zlib framing, auto-detected
        try:
            import zstandard
            return zstandard.ZstdDecompressor().decompressobj()
        except ImportError:
            pass
        try:
            from compression import zstd  # Python 3.14+
            return zstd.ZstdDecompressor()
        except ImportError:
            raise _Undecodable("no zstd decoder available") from None

    def feed(self, data: bytes) -> bytes:
        out = b""
        self.fed = True
        while data:
            try:
                out += self._d.decompress(data)
            except Exception as e:  # noqa: BLE001
                raise _Undecodable(str(e)) from None
            if getattr(self._d, "eof", False):
                data = getattr(self._d, "unused_data", b"") or b""
                if data:
                    self._d = self._new()  # a second member / frame
            else:
                break
        return out

    def finish(self) -> None:
        if self.fed and not getattr(self._d, "eof", True):
            raise _Undecodable("truncated compressed body")


async def _sniff_decode(it, depth: int = 0):
    """Yield the bytes of `it`, decoding any gzip/zlib/zstd layer recognised by its magic bytes (whatever the
    Content-Encoding header said). Raises _Undecodable when a body looks compressed but cannot be decoded."""
    ait = it.__aiter__()
    buf = b""
    while len(buf) < 4:
        try:
            buf += await ait.__anext__()
        except StopAsyncIteration:
            break
    kind = _sniff(buf)
    if kind is None:
        if buf:
            yield buf
        async for c in ait:
            yield c
        return
    if depth >= 4:
        raise _Undecodable("too many compression layers")

    async def decoded():
        dec, data = _Decoder(kind), buf
        while True:
            out = dec.feed(data)
            if out:
                yield out
            try:
                data = await ait.__anext__()
            except StopAsyncIteration:
                break
        dec.finish()

    async for c in _sniff_decode(decoded(), depth + 1):
        yield c


class BrokerError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _default_lookup(provider: str, profile: str) -> str | None:
    from ..config import get_key
    return get_key(provider, profile)


class CredBroker:
    def __init__(self, key_lookup: Callable[[str, str], str | None] | None = None,
                 upstreams: dict[str, str] | None = None, clock: Callable[[], float] = time.monotonic):
        self._lookup = key_lookup or _default_lookup
        self.upstreams = dict(UPSTREAMS if upstreams is None else upstreams)
        self._clock = clock
        # token -> (sid, provider, profile, expiry, ttl). Each accepted request moves the expiry to now + ttl, so a
        # long-lived agent process (Claude Code stays up across turns) keeps working while an unused one lapses.
        self._tokens: dict[str, tuple[str, str, str, float, float]] = {}
        self.port = 0  # set by the proxy that serves the routes
        self._client = None
        self.guard = None  # broker_policy.BrokerGuard: kill switch, spend limits, observed spend (set by agent_launch)

    # --- tokens -------------------------------------------------------------------------------------------
    def mint(self, sid: str, provider: str, ttl: float = DEFAULT_TTL_S, profile: str = "default") -> str:
        if provider not in self.upstreams:
            raise ValueError(f"Unknown provider: {provider}")
        ttl = max(1.0, min(float(ttl), MAX_TTL_S))
        token = PLACEHOLDER_PREFIX + secrets.token_urlsafe(32)
        self._tokens[token] = (sid, provider, profile, self._clock() + ttl, ttl)
        return token

    def revoke(self, sid: str) -> int:
        gone = [t for t, v in self._tokens.items() if v[0] == sid]
        for t in gone:
            del self._tokens[t]
        return len(gone)

    def _check(self, token: str, sid: str, provider: str) -> str:
        """Profile for a valid token, else BrokerError(401)."""
        rec = self._tokens.get(token)
        if rec is None:
            raise BrokerError(401, "Invalid credential.")
        r_sid, r_prov, profile, exp, ttl = rec
        if exp <= self._clock():
            self._tokens.pop(token, None)
            raise BrokerError(401, "Credential expired.")
        if not (hmac.compare_digest(r_sid, sid) and hmac.compare_digest(r_prov, provider)):
            raise BrokerError(401, "Invalid credential.")
        self._tokens[token] = (r_sid, r_prov, profile, self._clock() + ttl, ttl)
        return profile

    def env_for(self, sid: str, provider: str, ttl: float = DEFAULT_TTL_S, profile: str = "default") -> dict[str, str]:
        token = self.mint(sid, provider, ttl, profile)
        base = f"http://127.0.0.1:{self.port}/broker/{provider}/{quote(sid, safe='')}"
        if provider == "anthropic":
            return {"ANTHROPIC_BASE_URL": base, "ANTHROPIC_API_KEY": token}
        if provider == "openai":
            return {"OPENAI_BASE_URL": base + "/v1", "CODEX_API_KEY": token, "OPENAI_API_KEY": token}
        if provider == "claude_oauth":
            return {"ANTHROPIC_BASE_URL": base, "CLAUDE_CODE_OAUTH_TOKEN": token}
        raise ValueError(f"No env mapping for provider: {provider}")

    # --- serving ------------------------------------------------------------------------------------------
    def _http(self):
        if self._client is None:
            import httpx
            # trust_env=False: never route the upstream call back through an HTTP(S)_PROXY from our own environment.
            self._client = httpx.AsyncClient(trust_env=False, follow_redirects=False,
                                             timeout=httpx.Timeout(600.0, connect=15.0))
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def parse_route(self, target: str) -> tuple[str, str, str]:
        """'/broker/<provider>/<sid>/rest?q' -> (provider, sid, '/rest?q')."""
        parts = target.split("/", 4)  # ['', 'broker', provider, sid, rest]
        if len(parts) < 4 or parts[1] != "broker" or not parts[2] or not parts[3]:
            raise BrokerError(404, "Unknown route.")
        provider, sid = parts[2], unquote(parts[3])
        rest = "/" + parts[4] if len(parts) == 5 else "/"
        if "?" in sid:  # '/broker/p/sid?x' with no rest
            sid, _, q = sid.partition("?")
            rest = "/?" + q
        if provider not in self.upstreams:
            raise BrokerError(404, "Unknown provider.")
        if ".." in rest.split("?", 1)[0].split("/") or "\\" in rest:
            raise BrokerError(400, "Bad path.")
        return provider, sid, rest

    @staticmethod
    def _presented(headers: list[tuple[str, str]]) -> str:
        for name, value in headers:
            if name.lower() == "x-api-key" and value:
                return value.strip()
        for name, value in headers:
            if name.lower() == "authorization":
                scheme, _, cred = value.partition(" ")
                if scheme.lower() == "bearer" and cred.strip():
                    return cred.strip()
        return ""

    def precheck(self, target: str, headers: list[tuple[str, str]]) -> str:
        """Validate route + placeholder from the head alone (no body read yet). Returns the session id."""
        provider, sid, _rest = self.parse_route(target)
        self._check(self._presented(headers), sid, provider)
        return sid

    async def handle(self, writer, method: str, target: str, headers: list[tuple[str, str]], body: bytes,
                     send_head) -> tuple[int, str]:
        """Serve one broker request. `send_head(status, reason, headers)` writes the response head. Returns (status, note)
        and raises BrokerError before anything has been written."""
        provider, sid, rest = self.parse_route(target)
        profile = self._check(self._presented(headers), sid, provider)
        from . import broker_policy as bp

        g = self.guard
        if not bp.path_allowed(provider, rest, g.extra_paths() if g is not None else ()):
            raise BrokerError(403, f"This API path ({rest.split('?', 1)[0][:120]}) isn't allowed through "
                                   "GameDevWorkstation's key broker.")
        if why := bp.body_refusal(provider, rest, body, g.server_tools() if g is not None else bp.DEFAULT_SERVER_TOOLS):
            raise BrokerError(403, why)
        if g is not None and (r := g.refusal(sid, provider)) is not None:
            raise BrokerError(*r)
        sniff = bp.UsageSniffer()
        req_model = ""
        try:
            req_model = str((json.loads(body) or {}).get("model") or "") if body[:1] == b"{" else ""
        except (ValueError, AttributeError, UnicodeDecodeError):
            pass
        key = self._lookup(provider, profile)
        if not key:
            raise BrokerError(502, "No key is configured for this provider.")
        out = [(n, v) for n, v in headers if n.lower() not in _HOP]
        out.append(("accept-encoding", "identity"))
        if provider == "anthropic":
            out.append(("x-api-key", key))
        else:
            out.append(("authorization", f"Bearer {key}"))
        url = self.upstreams[provider].rstrip("/") + rest
        import httpx
        try:
            req = self._http().build_request(method, url, headers=out, content=body or None)
            resp = await self._http().send(req, stream=True)
        except httpx.HTTPError:
            raise BrokerError(502, "Upstream request failed.") from None
        try:
            # Encodings httpx can't decode (unknown, or br/zstd without their module) would reach the client as opaque
            # bytes the scrub can't read: refuse them.
            declared = [e.strip() for e in resp.headers.get("content-encoding", "").lower().split(",") if e.strip()]
            if any(e != "identity" and e not in _decodable_encodings() for e in declared):
                raise BrokerError(502, "Upstream response uses an encoding that cannot be inspected.")
            raw_head = [(n, v) for n, v in resp.headers.multi_items()
                        if n.lower() not in _HOP and n.lower() not in ("content-encoding",)]
            # Everything is decoded here (declared encodings by httpx, undeclared gzip/zlib/zstd by magic bytes) so the
            # scrub sees real bytes; content-encoding is never passed on.
            stream = _sniff_decode(resp.aiter_bytes()).__aiter__()
            first = b""
            try:
                while not first:
                    first = await stream.__anext__()
            except StopAsyncIteration:
                first = b""
            except (_Undecodable, httpx.HTTPError):
                raise BrokerError(502, "Upstream response could not be decoded for inspection.") from None
            reason, keep = self._scrub_head(resp.reason_phrase, raw_head, key)
            keep.append(("connection", "close"))
            if resp.status_code >= 400:
                data = first
                try:
                    while len(data) <= _MAX_ERROR_BODY:
                        data += await stream.__anext__()
                except StopAsyncIteration:
                    pass
                except (_Undecodable, httpx.HTTPError):
                    raise BrokerError(502, "Upstream response could not be decoded for inspection.") from None
                data = self._scrub_bytes(data, key)
                keep.append(("content-length", str(len(data))))
                send_head(resp.status_code, reason, keep)
                writer.write(data)
                await writer.drain()
                return resp.status_code, "upstream error"
            send_head(resp.status_code, reason, keep)
            await writer.drain()
            # Hold back only the longest key form minus one byte so a key split across chunks is still caught;
            # everything before that goes out the moment it arrives.
            tail = b""
            rx = self._key_forms(key)
            hold = self._hold(key)
            chunk = first
            try:
                while True:
                    if chunk:
                        if g is not None:
                            sniff.feed(chunk)
                        out, tail = self._scrub_stream(tail + chunk, rx, hold)
                        if out:
                            writer.write(out)
                            await writer.drain()
                    try:
                        chunk = await stream.__anext__()
                    except StopAsyncIteration:
                        break
            except (_Undecodable, httpx.HTTPError):
                writer.close()  # head already sent: cut the stream rather than pass on bytes that can't be scrubbed
                return resp.status_code, "undecodable body"
            if tail:
                writer.write(tail)
                await writer.drain()
            if g is not None:
                model, used = sniff.result()
                try:
                    g.record(sid, provider, model or req_model, used)
                except Exception:  # noqa: BLE001 — metering must never break the response
                    pass
            return resp.status_code, "ok"
        finally:
            await resp.aclose()

    # --- scrubbing ----------------------------------------------------------------------------------------
    @staticmethod
    @functools.lru_cache(maxsize=8)
    def _key_forms(key: str) -> re.Pattern[bytes] | None:
        """The key as it could show up in a response: as is, any letter case, with any character written as a
        percent escape (canonical or not), JSON \\uXXXX / \\xNN escape or HTML entity, as hex, as UTF-16 LE/BE, and
        base64 (standard and URL-safe) at each of the three byte alignments it can have inside a longer encoded text."""
        if not key:
            return None
        kb = key.encode()
        mixed = b"".join(_char_alt(b) for b in kb)
        hexed = rb"[ :,.\-]?".join(rb"(?:\\x|0x)?" + b"%02x" % b for b in kb)
        forms = {kb, quote(key, safe="").encode(), key.encode("utf-16-le"), key.encode("utf-16-be")}
        for o in range(3):
            enc = base64.b64encode(b"\0" * o + kb)
            part = enc[(o * 8 + 5) // 6: ((o + len(kb)) * 8) // 6]
            if len(part) >= 8:
                forms |= {part, part.replace(b"+", b"-").replace(b"/", b"_")}
        alts = [mixed, hexed] + [re.escape(f) for f in sorted(forms, key=len, reverse=True)]
        return re.compile(b"|".join(alts), re.I)

    @staticmethod
    def _hold(key: str) -> int:
        """Bytes (not counting whitespace) a stream must hold back: the longest form of the key, minus one, plus slack."""
        return _MAX_CHAR_FORM * len(key.encode()) + 16

    @staticmethod
    def _runs(data: bytes) -> list[tuple[int, int]]:
        """(start, end) of each stretch of `data` that is not whitespace / zero-width."""
        runs, i = [], 0
        for m in _SEP.finditer(data):
            if m.start() > i:
                runs.append((i, m.start()))
            i = m.end()
        if i < len(data):
            runs.append((i, len(data)))
        return runs

    @classmethod
    def _find_spans(cls, data: bytes, rx: re.Pattern[bytes], runs: list[tuple[int, int]] | None = None
                    ) -> list[tuple[int, int]]:
        """Merged (start, end) of every key form in `data`, also those hidden by line wrapping or inserted
        whitespace (found in a whitespace-stripped view and mapped back)."""
        spans = [m.span() for m in rx.finditer(data)]
        runs = cls._runs(data) if runs is None else runs
        if runs and runs != [(0, len(data))]:
            view = b"".join(data[a:b] for a, b in runs)
            soffs, off = [], 0
            for a, b in runs:
                soffs.append(off)
                off += b - a
            for m in rx.finditer(view):
                i = bisect.bisect_right(soffs, m.start()) - 1
                j = bisect.bisect_right(soffs, m.end() - 1) - 1
                spans.append((runs[i][0] + m.start() - soffs[i], runs[j][0] + m.end() - 1 - soffs[j] + 1))
        spans.sort()
        merged: list[list[int]] = []
        for a, b in spans:
            if merged and a <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        return [(a, b) for a, b in merged]

    @classmethod
    def _scrub_stream(cls, data: bytes, rx: re.Pattern[bytes] | None, hold: int) -> tuple[bytes, bytes]:
        """(bytes safe to send, raw tail to hold). The tail is the last `hold` non-whitespace bytes (and the whitespace
        between them) after redacting full matches, so a key form split across chunks is still caught."""
        if rx is None:
            return data, b""
        out, i = [], 0
        for a, b in cls._find_spans(data, rx):
            out.append(data[i:a] + b"[redacted]")
            i = b
        rest = data[i:]
        start, count = 0, 0
        for a, b in reversed(cls._runs(rest)):
            if count + (b - a) >= hold:
                start = b - (hold - count)
                break
            count += b - a
        start = max(start, len(rest) - (64 * hold + 65536))
        out.append(rest[:start])
        return b"".join(out), rest[start:]

    @classmethod
    def _scrub_head(cls, reason: str, headers: list[tuple[str, str]], key: str) -> tuple[str, list[tuple[str, str]]]:
        """Scrub the reason phrase and every header name and value. The head is scanned as one block, so a key split
        across two headers (or a name and its value) is caught too."""
        rx = cls._key_forms(key)
        if rx is None:
            return reason, list(headers)
        texts = [reason] + [t for n, v in headers for t in (n, v)]
        hit = [[] for _ in texts]  # per text: (start, end) pieces to redact

        def scan(idx: list[int]) -> None:  # scan the given texts joined as one block
            segs, block, pos = [], [], 0
            for k in idx:
                b = texts[k].encode("utf-8", "surrogateescape")
                segs.append((k, pos, pos + len(b)))
                block.append(b + b"\r\n")
                pos += len(b) + 2
            for x, z in cls._find_spans(b"".join(block), rx):
                for k, s, e in segs:
                    if z > s and x < e:
                        hit[k].append((max(x, s) - s, min(z, e) - s))

        scan(list(range(len(texts))))  # reason, then name/value of each header, in order
        scan([0] + [2 + 2 * h for h in range(len(headers))])  # the values alone (a key split across two headers)

        def red(k: int) -> tuple[str, bool]:
            b, out, i = texts[k].encode("utf-8", "surrogateescape"), [], 0
            for x, z in sorted(hit[k]):
                if z <= i:
                    continue
                out += [b[i:max(x, i)], b"[redacted]"]
                i = z
            out.append(b[i:])
            return b"".join(out).decode("utf-8", "surrogateescape"), bool(hit[k])

        new = []
        for h, (n, _v) in enumerate(headers):
            name, named = red(1 + 2 * h)
            new.append(("x-redacted" if named else n, red(2 + 2 * h)[0]))
        return red(0)[0], new

    @classmethod
    def _scrub(cls, text: str, key: str) -> str:
        return cls._scrub_bytes(text.encode("utf-8", "surrogateescape"), key).decode("utf-8", "surrogateescape") \
            if key else text

    @classmethod
    def _scrub_bytes(cls, data: bytes, key: str) -> bytes:
        rx = cls._key_forms(key)
        if rx is None:
            return data
        out, i = [], 0
        for a, b in cls._find_spans(data, rx):
            out.append(data[i:a] + b"[redacted]")
            i = b
        return b"".join(out) + data[i:]
