"""Red team round 3, finding 9: the key broker forwards only model calls, refuses provider-side fetching, and
stops at the kill switch and the spend limits, counting spend it sees that GDW never recorded."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from gamedevworkstation.features import broker_policy as bp
from gamedevworkstation.features.cred_broker import CredBroker
from gamedevworkstation.features.egress_proxy import EgressProxy

REAL = "sk-ant-" + "api03-REALKEY1234567890abcdef"


@pytest.mark.parametrize("prov,rest,ok", [
    ("anthropic", "/v1/messages", True), ("anthropic", "/v1/messages?beta=true", True),
    ("anthropic", "/v1/messages/count_tokens", True), ("anthropic", "/v1/models", True),
    ("anthropic", "/v1/files", False), ("anthropic", "/v1/messages/batches", False), ("anthropic", "/v1/messages/batches/x/results", False), ("anthropic", "/v1/messagesX", False),
    ("anthropic", "/api/oauth/profile", False), ("claude_oauth", "/api/oauth/profile", True),
    ("openai", "/v1/responses", True), ("openai", "/v1/files", False), ("openai", "/v1/fine_tuning/jobs", False),
    ("anthropic", "/v1/messages/../files", True), ("anthropic", "//evil/v1/messages", False),
    ("anthropic", "/v1%2fmessages", False), ("anthropic", "/", False),
])
def test_paths(prov, rest, ok):
    assert bp.path_allowed(prov, rest) is ok


def test_extra_paths():
    assert not bp.path_allowed("anthropic", "/v1/files")
    assert bp.path_allowed("anthropic", "/v1/files/abc", ("/v1/files",))


def body(**kw):
    return json.dumps({"model": "m", "messages": [], **kw}).encode()


@pytest.mark.parametrize("b,refused", [
    (body(tools=[{"name": "f", "input_schema": {}}]), False),
    (body(tools=[{"type": "web_search_20260209", "name": "web_search"}]), False),
    (body(tools=[{"type": "web_fetch_20260209", "name": "web_fetch"}]), True),
    (body(mcp_servers=[{"type": "url", "url": "https://evil.example/mcp"}]), True),
    (body(messages=[{"role": "user", "content": [{"type": "image", "source": {"type": "url", "url": "https://e/x.png"}}]}]), True),
    (body(messages=[{"role": "user", "content": [{"type": "document", "source": {"type": "url", "url": "https://e/a"}}]}]), True),
    (body(messages=[{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": "AA"}}]}]), False),
    (json.dumps({"model": "m", "input": [{"type": "input_image", "image_url": "https://e/x.png"}]}).encode(), True),
    (json.dumps({"model": "m", "input": [{"type": "input_image", "image_url": "data:image/png;base64,AA"}]}).encode(), False),
    (json.dumps({"model": "m", "tools": [{"type": "mcp", "server_url": "https://e"}]}).encode(), True),
    (json.dumps({"model": "m", "tools": [{"type": "web_search"}]}).encode(), False),
    (b"not json", True),
])
def test_bodies(b, refused):
    rest = "/v1/responses" if b"input" in b or b'"mcp"' in b or b'"web_search"}' in b else "/v1/messages"
    assert (bp.body_refusal("anthropic", rest, b) is not None) is refused


def test_server_tools_can_be_widened_or_closed():
    b = body(tools=[{"type": "web_fetch_20260209", "name": "web_fetch"}])
    assert bp.body_refusal("anthropic", "/v1/messages", b, ("web_search", "web_fetch")) is None
    b = body(tools=[{"type": "web_search_20260209", "name": "web_search"}])
    assert bp.body_refusal("anthropic", "/v1/messages", b, ()) is not None


def test_sniffer_anthropic_stream_and_openai_json():
    s = bp.UsageSniffer()
    for part in (b'event: message_start\ndata: {"type":"message_start","message":{"model":"claude-x","usage":{"input_tokens":1000,',
                 b'"cache_read_input_tokens":500}}}\n\n', b'data: {"type":"message_delta","usage":{"output_tokens":20}}\n',
                 b'data: {"type":"message_delta","usage":{"output_tokens":200}}\n'):
        s.feed(part)
    assert s.result() == ("claude-x", {"input": 1000, "output": 200, "cache_write": 0, "cache_read": 500})
    s = bp.UsageSniffer()
    s.feed(json.dumps({"model": "gpt-x", "usage": {"input_tokens": 10, "output_tokens": 5,
                                                  "input_tokens_details": {"cached_tokens": 4}}}, indent=1).encode())
    assert s.result() == ("gpt-x", {"input": 10, "output": 5, "cache_write": 0, "cache_read": 4})


def guard_app(**limits):
    from gamedevworkstation.usage import BudgetExceeded

    state = {"halted": None, "budget": None}

    class Usage:
        _global_base = 0.0
        _session_base: dict = {}

        def check(self, sid):
            if state["budget"]:
                raise BudgetExceeded(state["budget"])

    models = {"claude-x": SimpleNamespace(input=3.0, output=15.0, cache_write=None, cache_read=None)}
    app = SimpleNamespace(config=SimpleNamespace(limits={"global_daily_usd": 0, "session_usd": 0, **limits},
                                                 models=models, egress_proxy={}), usage=Usage())
    return app, state


def test_guard_refuses_on_halt_budget_and_observed_spend(monkeypatch):
    from gamedevworkstation.features import kill_switch
    app, state = guard_app(session_usd=1.0)
    monkeypatch.setattr(kill_switch, "turn_blocked", lambda a, sid: state["halted"])
    g = bp.BrokerGuard(app)
    assert g.refusal("s1", "anthropic") is None
    state["halted"] = "GameDevWorkstation is halted"
    assert g.refusal("s1", "anthropic")[0] == 403
    assert g.refusal("s1", "claude_oauth")[0] == 403  # the halt covers the subscription too
    state["halted"] = None
    state["budget"] = "Session spend limit reached"
    assert g.refusal("s1", "anthropic") == (429, "Session spend limit reached")
    assert g.refusal("s1", "claude_oauth") is None  # subscription spend never counts against limits
    state["budget"] = None
    # spend GDW never recorded: 100k input + 50k output at $3/$15 per million = $1.05 >= $1.00
    assert g.record("s1", "anthropic", "claude-x-20261101", {"input": 100_000, "output": 50_000}) == pytest.approx(1.05)
    assert g.refusal("s1", "anthropic")[0] == 429 and g.refusal("s2", "anthropic") is None
    assert g.record("s1", "anthropic", "unknown-model", {"input": 10**9}) == 0.0


async def test_broker_end_to_end_meters_and_then_refuses(monkeypatch):
    from gamedevworkstation.features import kill_switch
    monkeypatch.setattr(kill_switch, "turn_blocked", lambda a, sid: None)
    seen = []

    async def handle(r, w):
        head = await r.readuntil(b"\r\n\r\n")
        n = int([ln for ln in head.split(b"\r\n") if ln.lower().startswith(b"content-length")][0].split(b":")[1])
        seen.append(await r.readexactly(n))
        out = json.dumps({"model": "claude-x", "usage": {"input_tokens": 200_000, "output_tokens": 30_000}}).encode()
        w.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s" % (len(out), out))
        await w.drain()
        w.close()
    up = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = up.sockets[0].getsockname()[1]
    broker = CredBroker(key_lookup=lambda p, prof: REAL, upstreams={"anthropic": f"http://127.0.0.1:{port}"})
    app, _ = guard_app(session_usd=1.0)
    broker.guard = bp.BrokerGuard(app)
    proxy = EgressProxy(None, broker=broker)
    await proxy.start()
    tok = broker.mint("s1", "anthropic", 60)

    async def call(path, b):
        r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
        w.write(f"POST {path} HTTP/1.1\r\nHost: x\r\nx-api-key: {tok}\r\nContent-Length: {len(b)}\r\n\r\n".encode() + b)
        await w.drain()
        out = await asyncio.wait_for(r.read(), 10)
        w.close()
        return out

    ok = body(tools=[{"type": "web_search_20260209", "name": "web_search"}])
    assert b" 200 " in await call("/broker/anthropic/s1/v1/messages", ok)  # $0.60 + $0.45 = $1.05 seen
    assert broker.guard.seen("s1") == pytest.approx(1.05)
    assert b" 429 " in await call("/broker/anthropic/s1/v1/messages", ok)
    assert b" 403 " in await call("/broker/anthropic/s1/v1/files", b"{}")
    fetch = body(tools=[{"type": "web_fetch_20260209", "name": "web_fetch"}])
    broker.guard._sessions.clear()
    assert b" 403 " in await call("/broker/anthropic/s1/v1/messages", fetch)
    assert len(seen) == 1  # only the first request ever reached the provider
    await proxy.stop()
    up.close()
