import asyncio
import base64
import json

import pytest

from backend.gamedevworkstation.features.egress_proxy import EgressProxy, parse_hostport, BadRequest


class Approver:
    def __init__(self, status="approved", hang=False):
        self.status, self.hang, self.calls = status, hang, []

    async def ask(self, sid, kind, payload):
        self.calls.append((sid, kind, payload))
        if self.hang:
            await asyncio.sleep(60)
        return {"status": self.status}


async def echo_server():
    async def handle(r, w):
        while d := await r.read(1024):
            w.write(b"echo:" + d)
            await w.drain()
        w.close()
    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1]


async def http_server(body=b"hello"):
    seen = []

    async def handle(r, w):
        head = await r.readuntil(b"\r\n\r\n")
        seen.append(head)
        w.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
        await w.drain()
        w.close()
    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1], seen


def basic(sid, tok):
    return "Basic " + base64.b64encode(f"{sid}:{tok}".encode()).decode()


async def raw(port, data: bytes, read=True) -> bytes:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(data)
    await w.drain()
    out = b""
    if read:
        try:
            out = await asyncio.wait_for(r.read(65536), 5)
        except asyncio.TimeoutError:
            pass
    w.close()
    return out


class _AnyPort:
    def __contains__(self, _port):
        return True

    def add(self, _port):
        pass


ANY_PORT = _AnyPort()


@pytest.fixture
async def proxy(tmp_path):
    appr = Approver()
    p = EgressProxy(appr, tmp_path / "egress.jsonl", ask_timeout=0.3)
    p.local_allow_ports = ANY_PORT  # these tests use local servers as stand-ins for outside hosts
    p.appr = appr
    await p.start()
    yield p
    await p.stop()


def connect_req(host, port, auth=None):
    h = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
    if auth:
        h += f"Proxy-Authorization: {auth}\r\n"
    return (h + "\r\n").encode()


async def test_connect_loopback_allowed_and_tunnels(proxy):
    srv, up = await echo_server()
    tok = proxy.register_session("s1")
    r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
    w.write(connect_req("127.0.0.1", up, basic("s1", tok)))
    assert b"200" in await r.readuntil(b"\r\n\r\n")
    w.write(b"ping")
    assert await asyncio.wait_for(r.read(100), 5) == b"echo:ping"
    w.close()
    srv.close()
    log = [json.loads(x) for x in (proxy.log_path).read_text().splitlines()]
    assert log[-1]["allowed"] is True and log[-1]["sid"] == "s1" and log[-1]["host"] == "127.0.0.1"
    assert tok not in proxy.log_path.read_text()


async def test_407_without_or_with_bad_credentials(proxy):
    tok = proxy.register_session("s1")
    assert b" 407 " in await raw(proxy.port, connect_req("localhost", 1))
    assert b" 407 " in await raw(proxy.port, connect_req("localhost", 1, basic("s1", "nope")))
    assert b" 407 " in await raw(proxy.port, connect_req("localhost", 1, basic("s2", tok)))
    assert b" 407 " in await raw(proxy.port, connect_req("localhost", 1, "Basic !!!"))
    proxy.end_session("s1")
    assert b" 407 " in await raw(proxy.port, connect_req("localhost", 1, basic("s1", tok)))


async def test_model_host_allowed_without_asking(proxy):
    proxy._resolve = lambda h, p: _co(["93.184.216.34"])
    srv, up = await echo_server()

    async def conn(addr, port):
        return await asyncio.open_connection("127.0.0.1", up)
    proxy._connect_to = conn
    tok = proxy.register_session("s1")
    out = await raw(proxy.port, connect_req("api.anthropic.com", 443, basic("s1", tok)))
    assert b" 200 " in out and not proxy.appr.calls
    srv.close()


async def _co(v):
    return v


async def test_unknown_host_asks_once_then_remembers(proxy):
    proxy._resolve = lambda h, p: _co(["93.184.216.34"])
    srv, up = await echo_server()

    async def conn(addr, port):
        return await asyncio.open_connection("127.0.0.1", up)
    proxy._connect_to = conn
    tok = proxy.register_session("s1")
    a = basic("s1", tok)
    assert b" 200 " in await raw(proxy.port, connect_req("pypi.org", 443, a))
    assert b" 200 " in await raw(proxy.port, connect_req("pypi.org", 443, a))
    assert len(proxy.appr.calls) == 1
    sid, kind, payload = proxy.appr.calls[0]
    assert (sid, kind, payload["host"]) == ("s1", "egress", "pypi.org") and payload["registry"]
    # a second session has to ask again
    tok2 = proxy.register_session("s2")
    assert b" 200 " in await raw(proxy.port, connect_req("pypi.org", 443, basic("s2", tok2)))
    assert len(proxy.appr.calls) == 2
    srv.close()


async def test_denied_timeout_and_no_approver_refuse(tmp_path):
    for appr in (Approver("denied"), Approver(hang=True), None):
        p = EgressProxy(appr, tmp_path / "l.jsonl", ask_timeout=0.2)
        p.local_allow_ports = ANY_PORT
        await p.start()
        p._resolve = lambda h, pt: _co(["93.184.216.34"])
        tok = p.register_session("s1")
        out = await raw(p.port, connect_req("evil.example.com", 443, basic("s1", tok)))
        assert b" 403 " in out
        await p.stop()


async def test_denied_telemetry_host_never_asks(proxy):
    tok = proxy.register_session("s1")
    assert b" 403 " in await raw(proxy.port, connect_req("sentry.io", 443, basic("s1", tok)))
    assert not proxy.appr.calls


async def test_dns_rebind_to_metadata_refused(proxy):
    proxy._resolve = lambda h, p: _co(["169.254.169.254"])
    tok = proxy.register_session("s1")
    out = await raw(proxy.port, connect_req("api.anthropic.com", 443, basic("s1", tok)))
    assert b" 403 " in out
    # mixed answers (one public, one private) are refused too
    proxy._resolve = lambda h, p: _co(["93.184.216.34", "10.0.0.5"])
    assert b" 403 " in await raw(proxy.port, connect_req("api.anthropic.com", 443, basic("s1", tok)))
    # a "localhost"-style name that resolves off-loopback is refused
    proxy._resolve = lambda h, p: _co(["10.0.0.5"])
    assert b" 403 " in await raw(proxy.port, connect_req("localhost", 80, basic("s1", tok)))
    assert json.loads(proxy.log_path.read_text().splitlines()[0])["allowed"] is False


async def test_ip_literal_private_asks_and_is_refused_even_if_approved(proxy):
    tok = proxy.register_session("s1")
    out = await raw(proxy.port, connect_req("169.254.169.254", 80, basic("s1", tok)))
    assert b" 403 " in out


async def test_plain_http_forward_strips_proxy_headers(proxy):
    srv, up, seen = await http_server(b"hello")
    tok = proxy.register_session("s1")
    req = (f"GET http://127.0.0.1:{up}/x?y=1 HTTP/1.1\r\nHost: 127.0.0.1:{up}\r\n"
           f"Proxy-Authorization: {basic('s1', tok)}\r\n\r\n").encode()
    out = await raw(proxy.port, req)
    assert out.endswith(b"hello") and b" 200 " in out
    assert b"GET /x?y=1 HTTP/1.1" in seen[0] and b"Proxy-Authorization" not in seen[0]
    srv.close()


async def test_plain_http_without_creds_407(proxy):
    out = await raw(proxy.port, b"GET http://127.0.0.1:1/ HTTP/1.1\r\nHost: x\r\n\r\n")
    assert b" 407 " in out


@pytest.mark.parametrize("data", [
    b"GARBAGE\r\n\r\n",
    b"CONNECT localhost:80  HTTP/1.1\r\n\r\n",                      # double space
    b"connect localhost:80 HTTP/1.1\r\n\r\n",                       # lowercase method
    b"CONNECT localhost:80 HTTP/2.0\r\n\r\n",
    b"GET http://localhost/ HTTP/1.1\nHost: x\n\n\r\n\r\n",         # bare LF
    b"CONNECT localhost:80 HTTP/1.1\r\nBad Header : x\r\n\r\n",     # space before colon
    b"CONNECT localhost:80 HTTP/1.1\r\n folded: x\r\n\r\n",         # obs-fold
    b"CONNECT localhost:80 HTTP/1.1\r\nX: a\x00b\r\n\r\n",          # NUL
    b"CONNECT localhost:80 HTTP/1.1\r\nX: a\rb\r\n\r\n",            # stray CR
    b"POST http://localhost/ HTTP/1.1\r\nContent-Length: 4\r\nTransfer-Encoding: chunked\r\n\r\n",
    b"POST http://localhost/ HTTP/1.1\r\nContent-Length: 4\r\nContent-Length: 5\r\n\r\n",
    b"POST http://localhost/ HTTP/1.1\r\nContent-Length: -1\r\n\r\n",
    b"CONNECT local host:80 HTTP/1.1\r\n\r\n",
    b"CONNECT user@localhost:80 HTTP/1.1\r\n\r\n",
    b"CONNECT localhost:99999 HTTP/1.1\r\n\r\n",
    b"CONNECT [::1 HTTP/1.1\r\n\r\n",
])
async def test_malformed_requests_get_4xx_not_a_tunnel(proxy, data):
    tok = proxy.register_session("s1")
    # attach valid credentials where the head allows, so the refusal is about the request itself
    if data.startswith((b"POST http", b"CONNECT local", b"CONNECT user", b"CONNECT localhost:99999", b"CONNECT [")):
        data = data.replace(b"\r\n\r\n", b"\r\nProxy-Authorization: " + basic("s1", tok).encode() + b"\r\n\r\n", 1)
    out = await raw(proxy.port, data)
    status = int(out.split(b" ")[1])
    assert status in (400, 407, 501), out


async def test_oversized_head_431(proxy):
    out = await raw(proxy.port, b"GET http://a/ HTTP/1.1\r\nX: " + b"a" * 70000 + b"\r\n\r\n")
    assert b" 431 " in out


async def test_pipelined_request_not_smuggled(proxy):
    """A second request pipelined behind a CONNECT-less forward must not reach the upstream."""
    srv, up, seen = await http_server()
    tok = proxy.register_session("s1")
    a = basic("s1", tok)
    req = (f"GET http://127.0.0.1:{up}/ HTTP/1.1\r\nHost: h\r\nProxy-Authorization: {a}\r\n\r\n"
           f"GET http://127.0.0.1:{up}/evil HTTP/1.1\r\nHost: h\r\n\r\n").encode()
    await raw(proxy.port, req)
    assert len(seen) == 1 and b"/evil" not in seen[0]
    srv.close()


def test_env_for_and_parse(tmp_path):
    p = EgressProxy(None)
    p.local_allow_ports = ANY_PORT
    with pytest.raises(RuntimeError):
        p.env_for("s1")
    p.port = 1234
    env = p.env_for("s/1")
    assert env["HTTPS_PROXY"].startswith("http://s%2F1:") and env["HTTPS_PROXY"].endswith("@127.0.0.1:1234")
    assert env["https_proxy"] == env["HTTPS_PROXY"] == env["ALL_PROXY"] == env["all_proxy"]
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1"
    assert parse_hostport("Example.COM.:8443") == ("example.com", 8443)
    assert parse_hostport("[::1]:80") == ("::1", 80)
    with pytest.raises(BadRequest):
        parse_hostport("example.com")


async def _approve_conn(proxy):
    proxy._resolve = lambda h, p: _co(["93.184.216.34"])
    srv, up = await echo_server()

    async def conn(addr, port):
        return await asyncio.open_connection("127.0.0.1", up)
    proxy._connect_to = conn
    return srv


async def test_approval_is_per_host_and_port_and_card_states_the_port(proxy):
    srv = await _approve_conn(proxy)
    a = basic("s1", proxy.register_session("s1"))
    assert b" 200 " in await raw(proxy.port, connect_req("files.example", 443, a))
    proxy.appr.status = "denied"
    assert b" 403 " in await raw(proxy.port, connect_req("files.example", 22, a))
    assert b" 200 " in await raw(proxy.port, connect_req("files.example", 443, a))  # still approved
    payload = proxy.appr.calls[0][2]
    assert payload["port"] == 443 and "files.example:443" in payload["summary"]
    srv.close()


def test_allow_rules_may_carry_a_port_and_default_to_443_80():
    p = EgressProxy(None, extra_allow=("a.example", "b.example:8080", "*.c.example:9000"))
    p.local_allow_ports = ANY_PORT
    assert p.classify("a.example", 443) == p.classify("a.example", 80) == "allow"
    assert p.classify("a.example", 22) == "ask"
    assert p.classify("b.example", 8080) == "allow" and p.classify("b.example", 443) == "ask"
    assert p.classify("x.c.example", 9000) == "allow" and p.classify("x.c.example", 443) == "ask"
    assert p.classify("api.anthropic.com", 443) == "allow" and p.classify("api.anthropic.com", 22) == "ask"


async def test_connection_caps_return_503(monkeypatch):
    from backend.gamedevworkstation.features import egress_proxy as ep
    monkeypatch.setattr(ep, "MAX_CONN_PREAUTH", 3)
    p = EgressProxy(None)
    p.local_allow_ports = ANY_PORT
    await p.start()
    held = [await asyncio.open_connection("127.0.0.1", p.port) for _ in range(3)]
    await asyncio.sleep(0.1)
    assert b" 503 " in await raw(p.port, b"GET http://x/ HTTP/1.1\r\n\r\n")
    for _, w in held:
        w.close()
    await asyncio.sleep(0.1)
    # per-session cap: authenticated tunnels beyond the cap are refused with 503
    monkeypatch.setattr(ep, "MAX_CONN_SESSION", 2)
    srv, up = await echo_server()
    a = basic("s1", p.register_session("s1"))
    tunnels = []
    for _ in range(2):
        r, w = await asyncio.open_connection("127.0.0.1", p.port)
        w.write(connect_req("127.0.0.1", up, a))
        assert b" 200 " in await r.readuntil(b"\r\n\r\n")
        tunnels.append(w)
    assert b" 503 " in await raw(p.port, connect_req("127.0.0.1", up, a))
    for w in tunnels:
        w.close()
    srv.close()
    await p.stop()


async def test_end_session_closes_open_tunnels():
    srv, up = await echo_server()
    p = EgressProxy(None)
    p.local_allow_ports = ANY_PORT
    await p.start()
    a = basic("s1", p.register_session("s1"))
    r, w = await asyncio.open_connection("127.0.0.1", p.port)
    w.write(connect_req("127.0.0.1", up, a))
    await r.readuntil(b"\r\n\r\n")
    p.end_session("s1")
    w.write(b"x")
    try:  # closed: EOF, or a reset because the client's byte reached an already-closed socket
        got = await asyncio.wait_for(r.read(100), 2)
    except ConnectionResetError:
        got = b""
    assert got == b""
    w.close()
    srv.close()
    await p.stop()


async def test_idle_tunnel_is_closed(monkeypatch):
    from backend.gamedevworkstation.features import egress_proxy as ep
    monkeypatch.setattr(ep, "IDLE_TIMEOUT", 0.3)
    srv, up = await echo_server()
    p = EgressProxy(None)
    p.local_allow_ports = ANY_PORT
    await p.start()
    a = basic("s1", p.register_session("s1"))
    r, w = await asyncio.open_connection("127.0.0.1", p.port)
    w.write(connect_req("127.0.0.1", up, a))
    await r.readuntil(b"\r\n\r\n")
    assert await asyncio.wait_for(r.read(100), 3) == b""  # no bytes either way -> closed
    w.close()
    srv.close()
    await p.stop()


async def test_idle_plain_forward_is_closed(monkeypatch):
    from backend.gamedevworkstation.features import egress_proxy as ep
    monkeypatch.setattr(ep, "IDLE_TIMEOUT", 0.3)

    async def silent(r, w):
        await r.readuntil(b"\r\n\r\n")
        await asyncio.sleep(30)
    srv = await asyncio.start_server(silent, "127.0.0.1", 0)
    up = srv.sockets[0].getsockname()[1]
    p = EgressProxy(None)
    p.local_allow_ports = ANY_PORT
    await p.start()
    a = basic("s1", p.register_session("s1"))
    r, w = await asyncio.open_connection("127.0.0.1", p.port)
    w.write(f"GET http://127.0.0.1:{up}/ HTTP/1.1\r\nProxy-Authorization: {a}\r\n\r\n".encode())
    assert await asyncio.wait_for(r.read(100), 3) == b""
    w.close()
    srv.close()
    await p.stop()


async def test_pending_card_cap_per_session_and_lifetime(monkeypatch):
    from backend.gamedevworkstation.features import egress_proxy as ep
    appr = Approver(hang=True)
    p = EgressProxy(appr, ask_timeout=30)
    p.local_allow_ports = ANY_PORT
    await p.start()
    a = basic("s1", p.register_session("s1"))
    outs = await asyncio.gather(*[_short(p.port, connect_req(f"h{i}.example", 443, a)) for i in range(8)])
    assert len(appr.calls) == ep.MAX_PENDING_CARDS
    assert sum(b" 403 " in o for o in outs) == 8 - ep.MAX_PENDING_CARDS
    await p.stop()
    # lifetime cap
    monkeypatch.setattr(ep, "MAX_CARDS_PER_SESSION", 2)
    appr = Approver("denied")
    p = EgressProxy(appr, ask_timeout=5)
    p.local_allow_ports = ANY_PORT
    await p.start()
    p._resolve = lambda h, pt: _co(["93.184.216.34"])
    a = basic("s1", p.register_session("s1"))
    for i in range(4):
        assert b" 403 " in await raw(p.port, connect_req(f"g{i}.example", 443, a))
    assert len(appr.calls) == 2
    await p.stop()


async def _short(port, data):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(data)
    await w.drain()
    try:
        return await asyncio.wait_for(r.read(1000), 0.5)
    except asyncio.TimeoutError:
        return b""
    finally:
        w.close()


def test_other_local_ports_ask_and_gdws_own_pass():
    """Red team rt09: the proxy forwarded to any local port (GDW's backend, other apps' servers) with no card."""
    p = (EgressProxy)(None)
    assert p.classify("127.0.0.1", 5432) == "ask" and p.classify("localhost", 8765) == "ask"
    p.local_allow_ports.add(8765)
    assert p.classify("localhost", 8765) == "allow" and p.classify("::1", 8765) == "allow"
