"""Credential broker: agents get short-lived placeholder tokens, never the real API key.

The egress proxy serves reverse routes `http://127.0.0.1:PORT/broker/<provider>/<sid>/...`. A request is accepted only
with a live placeholder minted for that exact session and provider (`x-api-key` or `Authorization: Bearer`). The
placeholder is swapped for the real key (looked up per request, never stored here) and the request is forwarded over
TLS to the real upstream; the response is streamed back (SSE included). The real key is scrubbed from upstream
headers and error bodies, and is never put in the environment, logs or any response.
"""
from __future__ import annotations

import base64
import hmac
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
            keep = [(n, self._scrub(v, key)) for n, v in resp.headers.multi_items()
                    if n.lower() not in _HOP and n.lower() not in ("content-encoding",)]
            keep.append(("connection", "close"))
            # The upstream was asked for identity encoding; a body compressed anyway is decoded here so the scrub sees
            # the real bytes (content-encoding is never passed on).
            encoded = resp.headers.get("content-encoding", "identity").lower() not in ("", "identity")
            body_iter = resp.aiter_bytes if encoded else resp.aiter_raw
            if resp.status_code >= 400:
                data = b""
                async for chunk in body_iter():
                    data += chunk
                    if len(data) > _MAX_ERROR_BODY:
                        break
                data = self._scrub_bytes(data, key)
                keep.append(("content-length", str(len(data))))
                send_head(resp.status_code, resp.reason_phrase, keep)
                writer.write(data)
                await writer.drain()
                return resp.status_code, "upstream error"
            send_head(resp.status_code, resp.reason_phrase, keep)
            await writer.drain()
            # Hold back only the last len(key)-1 bytes so a key split across chunks is still caught; everything
            # before that goes out the moment it arrives.
            tail = b""
            rx = self._key_forms(key)
            hold = 2 * len(key) + 8  # longest form (base64 or percent-encoded) minus one, with room to spare
            async for chunk in body_iter():
                out, tail = self._scrub_stream(tail + chunk, rx, hold)
                if out:
                    writer.write(out)
                    await writer.drain()
            if tail:
                writer.write(tail)
                await writer.drain()
            return resp.status_code, "ok"
        finally:
            await resp.aclose()

    @staticmethod
    def _key_forms(key: str) -> re.Pattern[bytes] | None:
        """The key as it could show up in a response: as is, in any letter case, percent-encoded, and base64
        (standard and URL-safe) at each of the three byte alignments it can have inside a longer encoded text."""
        if not key:
            return None
        kb = key.encode()
        forms = {kb, quote(key, safe="").encode()}
        for o in range(3):
            enc = base64.b64encode(b"\0" * o + kb)
            part = enc[(o * 8 + 5) // 6: ((o + len(kb)) * 8) // 6]
            if len(part) >= 8:
                forms |= {part, part.replace(b"+", b"-").replace(b"/", b"_")}
        return re.compile(b"|".join(re.escape(f) for f in sorted(forms, key=len, reverse=True)), re.I)

    @staticmethod
    def _scrub_stream(data: bytes, rx: re.Pattern[bytes] | None, hold: int) -> tuple[bytes, bytes]:
        """(bytes safe to send, raw tail to hold). The tail is the last `hold` bytes after redacting full matches,
        so a key form split across chunks is still caught."""
        if rx is None:
            return data, b""
        out, i = [], 0
        for m in rx.finditer(data):
            out.append(data[i:m.start()] + b"[redacted]")
            i = m.end()
        rest = data[i:]
        keep = min(hold, len(rest))
        out.append(rest[:len(rest) - keep])
        return b"".join(out), rest[len(rest) - keep:]

    @classmethod
    def _scrub(cls, text: str, key: str) -> str:
        return cls._scrub_bytes(text.encode("utf-8", "surrogateescape"), key).decode("utf-8", "surrogateescape") \
            if key else text

    @classmethod
    def _scrub_bytes(cls, data: bytes, key: str) -> bytes:
        rx = cls._key_forms(key)
        return rx.sub(b"[redacted]", data) if rx is not None else data
