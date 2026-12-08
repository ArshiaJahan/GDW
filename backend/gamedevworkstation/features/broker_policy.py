"""What the credential broker (cred_broker.py) will forward, and the spend it sees.

The broker adds the real key to each request. Without limits that made it a general key-holding relay: any provider
path (files, batches, fine-tuning), provider-side fetches of URLs the agent picks (web_fetch, remote MCP servers,
URL image/document sources) that skip the egress cards, and a loop on a live placeholder that spends past GDW's caps
without GDW ever recording it (red team round 3, finding 9). So:

- paths: only the model APIs agents need (PATH_ALLOW), plus [egress_proxy] broker_extra_paths;
- bodies: no server-side fetching tools or URL sources ([egress_proxy] broker_server_tools lists the server tools
  allowed, by default only web search, which Claude Code's WebSearch uses);
- before forwarding: refused while GDW is halted, the session's trip-wire fired, or a spend limit is reached;
- after: the response's token usage is priced and counted per session and per day; once that observed spend reaches
  the same limits, the broker refuses too. It isn't written to the usage table (GDW records the CLIs' own usage
  reports), so nothing is counted twice; it only catches spend GDW never sees.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

log = logging.getLogger(__name__)

# Path prefixes (before any '?') each provider route may use.
PATH_ALLOW: dict[str, tuple[str, ...]] = {
    "anthropic": ("/v1/messages", "/v1/models"),
    # Claude Code on a subscription also calls its account endpoints under /api/ (profile, roles, settings).
    "claude_oauth": ("/v1/messages", "/v1/models", "/api/"),
    "openai": ("/v1/responses", "/v1/chat/completions", "/v1/models", "/v1/embeddings"),
}
# Under an allowed prefix but not a live model call: batch jobs spend later, out of the broker's sight.
PATH_DENY: tuple[str, ...] = ("/v1/messages/batches",)
DEFAULT_SERVER_TOOLS = ("web_search",)
# Server-side tools that make the provider fetch or call something the agent names.
_FETCHING_TOOLS = ("web_fetch", "web_search", "mcp", "url_context")
MAX_INSPECT_BODY = 64 * 1024 * 1024


def path_allowed(provider: str, rest: str, extra: tuple[str, ...] = ()) -> bool:
    path = rest.split("?", 1)[0]
    if "//" in path or "%" in path:  # no encoded or doubled separators: the prefix match must mean what it says
        return False
    if any(path == d or path.startswith(d + "/") for d in PATH_DENY) and not any(
            path == e or path.startswith(e.rstrip("/") + "/") for e in extra):
        return False
    allowed = PATH_ALLOW.get(provider, ()) + tuple(e for e in extra if e.startswith("/"))
    return any(path == p.rstrip("/") or path.startswith(p if p.endswith("/") else p + "/") or path == p
               for p in allowed)


def _tool_kind(tool: Any) -> str:
    if not isinstance(tool, dict):
        return ""
    return str(tool.get("type") or "").lower()


def body_refusal(provider: str, rest: str, body: bytes, server_tools: tuple[str, ...] = DEFAULT_SERVER_TOOLS
                 ) -> str | None:
    """Why this request body may not go upstream, else None. Only model calls carry bodies worth checking."""
    path = rest.split("?", 1)[0]
    if not body or not any(path.startswith(p) for p in ("/v1/messages", "/v1/responses", "/v1/chat/completions")):
        return None
    if len(body) > MAX_INSPECT_BODY:
        return "Request too large to inspect."
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return "Request body isn't JSON, so it can't be checked."
    if not isinstance(data, dict):
        return "Request body isn't a JSON object."
    if data.get("mcp_servers"):
        return "Requests that make the provider connect to MCP servers aren't allowed through the broker."
    allowed = tuple(t.lower() for t in server_tools)
    for tool in data.get("tools") or []:
        kind = _tool_kind(tool)
        if not kind or kind in ("function", "custom"):
            continue
        if any(kind.startswith(f) for f in _FETCHING_TOOLS) and not any(kind.startswith(a) for a in allowed):
            return f"Server-side tool '{kind}' isn't allowed through the broker (it fetches what the agent names)."
        if kind == "mcp":
            return "Remote MCP tools aren't allowed through the broker."
    if (u := _find_url_source(data)) is not None:
        return f"Content the provider would fetch from a URL ({u[:80]}) isn't allowed through the broker."
    return None


def _find_url_source(node: Any, depth: int = 0) -> str | None:
    """A URL the provider would download: Anthropic {"source": {"type": "url", "url": ...}}, OpenAI image_url /
    file_url strings (data: URLs are inline and fine)."""
    if depth > 64:
        return "(too deeply nested)"
    if isinstance(node, dict):
        src = node.get("source")
        if isinstance(src, dict) and str(src.get("type") or "").lower() == "url":
            return str(src.get("url") or "url")
        for k in ("image_url", "file_url", "url"):
            v = node.get(k)
            if isinstance(v, dict):
                v = v.get("url")
            if isinstance(v, str) and v.lower().startswith(("http://", "https://", "ftp://")) and \
                    (k != "url" or str(node.get("type") or "").lower() in ("image", "document", "file", "url",
                                                                            "input_image", "input_file")):
                return v
        for v in node.values():
            if (r := _find_url_source(v, depth + 1)) is not None:
                return r
    elif isinstance(node, list):
        for v in node:
            if (r := _find_url_source(v, depth + 1)) is not None:
                return r
    return None


class UsageSniffer:
    """Picks the model's token usage out of a response as it streams by (JSON or server-sent events), with a
    bounded buffer. result() -> (model, {input, output, cache_write, cache_read})."""

    MAX_LINE = 1 << 20

    def __init__(self) -> None:
        self._buf = b""
        self._whole = b""
        self._whole_ok = True
        self.model = ""
        self.usage = {"input": 0, "output": 0, "cache_write": 0, "cache_read": 0}

    def feed(self, data: bytes) -> None:
        if self._whole_ok:
            if len(self._whole) + len(data) <= 4 * self.MAX_LINE:
                self._whole += data
            else:
                self._whole_ok, self._whole = False, b""
        self._buf += data
        while b"\n" in self._buf:
            line, self._buf = self._buf.split(b"\n", 1)
            self._line(line)
        if len(self._buf) > self.MAX_LINE:
            self._buf = b""

    def _line(self, line: bytes) -> None:
        line = line.strip()
        if line.startswith(b"data:"):
            line = line[5:].strip()
        if not line.startswith(b"{"):
            return
        try:
            self._event(json.loads(line))
        except (ValueError, UnicodeDecodeError):
            pass

    def _event(self, ev: Any) -> None:
        if not isinstance(ev, dict):
            return
        for holder in (ev, ev.get("message"), ev.get("response")):
            if isinstance(holder, dict):
                if isinstance(holder.get("model"), str) and holder["model"]:
                    self.model = holder["model"]
                if isinstance(holder.get("usage"), dict):
                    self._take(holder["usage"])

    def _take(self, u: dict) -> None:
        def num(*keys: str) -> int | None:
            for k in keys:
                v = u.get(k)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    return int(v)
            return None

        # Streams report cumulative counts (message_delta's output_tokens, response.completed's usage): keep maxima.
        for name, keys in (("input", ("input_tokens", "prompt_tokens")), ("output", ("output_tokens", "completion_tokens")),
                           ("cache_write", ("cache_creation_input_tokens",)), ("cache_read", ("cache_read_input_tokens",))):
            v = num(*keys)
            if v is not None:
                self.usage[name] = max(self.usage[name], v)
        details = u.get("input_tokens_details") or u.get("prompt_tokens_details")
        if isinstance(details, dict) and isinstance(details.get("cached_tokens"), int):
            self.usage["cache_read"] = max(self.usage["cache_read"], details["cached_tokens"])

    def result(self) -> tuple[str, dict]:
        if self._buf:
            self._line(self._buf)
            self._buf = b""
        if self._whole_ok and self._whole.strip().startswith(b"{"):
            try:
                self._event(json.loads(self._whole))
            except (ValueError, UnicodeDecodeError):
                pass
        return self.model, dict(self.usage)


class BrokerGuard:
    """The app-side checks the broker makes per request: kill switch, trip-wires, spend limits, and the spend the
    broker itself has seen. Built by agent_launch.start for the app's broker."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._day = ""
        self._day_total = 0.0
        self._sessions: dict[str, float] = {}

    def _cfg(self) -> dict:
        return dict(getattr(self.app.config, "egress_proxy", None) or {})

    def extra_paths(self) -> tuple[str, ...]:
        return tuple(str(x) for x in (self._cfg().get("broker_extra_paths") or []))

    def server_tools(self) -> tuple[str, ...]:
        v = self._cfg().get("broker_server_tools")
        return DEFAULT_SERVER_TOOLS if v is None else tuple(str(x) for x in v)

    def _roll(self) -> None:
        d = time.strftime("%Y-%m-%d")
        if d != self._day:
            self._day, self._day_total = d, 0.0

    def refusal(self, sid: str, provider: str) -> tuple[int, str] | None:
        """(status, message) when this session may not call the model now, else None."""
        try:
            from . import kill_switch

            if why := kill_switch.turn_blocked(self.app, sid):
                return 403, why
        except Exception:  # noqa: BLE001 — the kill switch failing closed would block everything; log and go on
            log.warning("broker: kill-switch check failed", exc_info=True)
        if provider == "claude_oauth":
            return None  # the subscription: its cost is an estimate and never counts against the limits
        usage = getattr(self.app, "usage", None)
        if usage is not None:
            from ..usage import BudgetExceeded

            try:
                usage.check(sid)
            except BudgetExceeded as e:
                return 429, str(e)
            lim = getattr(self.app.config, "limits", {}) or {}
            self._roll()
            g = float(lim.get("global_daily_usd") or 0)
            if g and self._day_total >= g + float(getattr(usage, "_global_base", 0.0) or 0):
                return 429, (f"Daily spend limit reached for model calls through GameDevWorkstation's key broker "
                             f"(about ${self._day_total:.2f} seen today).")
            s = float(lim.get("session_usd") or 0)
            seen = self._sessions.get(sid, 0.0)
            if s and seen >= s + float((getattr(usage, "_session_base", {}) or {}).get(sid, 0.0)):
                return 429, (f"Session spend limit reached for model calls through GameDevWorkstation's key broker "
                             f"(about ${seen:.2f} seen in this session).")
        return None

    def record(self, sid: str, provider: str, model: str, usage: dict) -> float:
        """Count what a response cost (by GDW's price list; unknown models count nothing). Returns the cost."""
        if provider == "claude_oauth" or not model:
            return 0.0
        try:
            mc = self.app.config.models.get(model)
            if mc is None:  # a dated id like claude-opus-5-5-20261101: match the configured prefix
                mc = next((m for mid, m in self.app.config.models.items() if model.startswith(mid)), None)
        except Exception:  # noqa: BLE001
            mc = None
        if mc is None:
            return 0.0
        per = 1_000_000
        cw = mc.cache_write if mc.cache_write is not None else mc.input * 1.25
        cr = mc.cache_read if mc.cache_read is not None else mc.input * 0.1
        cost = (usage.get("input", 0) * mc.input + usage.get("output", 0) * mc.output
                + usage.get("cache_write", 0) * cw + usage.get("cache_read", 0) * cr) / per
        self._roll()
        self._day_total += cost
        self._sessions[sid] = self._sessions.get(sid, 0.0) + cost
        return cost

    def seen(self, sid: str) -> float:
        return self._sessions.get(sid, 0.0)
