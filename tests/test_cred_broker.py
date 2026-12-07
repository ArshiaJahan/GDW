import asyncio

import pytest

from backend.gamedevworkstation.features.cred_broker import CredBroker
from backend.gamedevworkstation.features.egress_proxy import EgressProxy

REAL = "sk-ant-" + "api03-REALKEY1234567890abcdef"


async def fake_upstream(mode="ok"):
    seen = []

    async def handle(r, w):
        head = await r.readuntil(b"\r\n\r\n")
        low = head.lower()
        n = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                n = int(line.split(b":")[1])
        body = await r.readexactly(n) if n else b""
        seen.append((head, body))
        if mode == "error":
            msg = b'{"error":"bad key ' + REAL.encode() + b'"}'
            w.write(b"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n%s"
                    % (len(msg), msg))
        elif mode == "sse":
            w.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
            await w.drain()
            pad = b"data: 1 " + b"x" * 80 + b"\n\n"  # longer than the key: only the last len(key)-1 bytes are held
            w.write(b"%x\r\n%s\r\n" % (len(pad), pad))
            await w.drain()
            await asyncio.sleep(0.5)  # a client that buffers would see nothing until here
            w.write(b"9\r\ndata: 2\n\n\r\n0\r\n\r\n")
        else:
            out = b'{"ok":true}'
            w.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nX-Echo: " + REAL.encode()
                    + b"\r\nContent-Length: %d\r\n\r\n%s" % (len(out), out))
        await w.drain()
        w.close()
    srv = await asyncio.start_server(handle, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1], seen


async def setup(mode="ok", clock=None, lookup=lambda p, prof: REAL):
    srv, up, seen = await fake_upstream(mode)
    kw = {"clock": clock} if clock else {}
    broker = CredBroker(key_lookup=lookup, upstreams={"anthropic": f"http://127.0.0.1:{up}",
                                                      "openai": f"http://127.0.0.1:{up}"}, **kw)
    proxy = EgressProxy(None, broker=broker)
    await proxy.start()
    return srv, proxy, broker, seen


async def call(port, path, key=None, header="x-api-key", body=b'{"m":1}', read=True):
    r, w = await asyncio.open_connection("127.0.0.1", port)
    h = f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {len(body)}\r\n"
    if key:
        h += f"{header}: {'Bearer ' + key if header == 'authorization' else key}\r\n"
    w.write(h.encode() + b"\r\n" + body)
    await w.drain()
    out = await asyncio.wait_for(r.read(), 10) if read else b""
    w.close()
    return out


async def test_key_injected_upstream_never_visible_to_client():
    srv, proxy, broker, seen = await setup()
    env = broker.env_for("s1", "anthropic")
    assert REAL not in "".join(env.values())
    tok = env["ANTHROPIC_API_KEY"]
    base = env["ANTHROPIC_BASE_URL"]
    assert base.startswith(f"http://127.0.0.1:{proxy.port}/broker/anthropic/s1")
    out = await call(proxy.port, "/broker/anthropic/s1/v1/messages?x=1", tok)
    assert b" 200 " in out and b'{"ok":true}' in out
    assert REAL.encode() not in out and b"[redacted]" in out  # echoed header was scrubbed
    head, body = seen[0]
    assert f"x-api-key: {REAL}".encode() in head.lower().replace(b"x-api-key", b"x-api-key") or REAL.encode() in head
    assert tok.encode() not in head and b"POST /v1/messages?x=1 HTTP/1.1" in head and body == b'{"m":1}'
    await proxy.stop()
    srv.close()


async def test_openai_bearer_roundtrip():
    srv, proxy, broker, seen = await setup()
    env = broker.env_for("s1", "openai")
    assert env["OPENAI_BASE_URL"].endswith("/broker/openai/s1/v1") and env["CODEX_API_KEY"].startswith("gdw-ph-")
    out = await call(proxy.port, "/broker/openai/s1/v1/responses", env["CODEX_API_KEY"], "authorization")
    assert b" 200 " in out
    assert f"authorization: Bearer {REAL}".encode() in seen[0][0].lower().replace(b"authorization", b"authorization") \
        or f"Bearer {REAL}".encode() in seen[0][0]
    await proxy.stop()
    srv.close()


async def test_missing_wrong_session_provider_and_revoked_refused():
    srv, proxy, broker, seen = await setup()
    t1 = broker.mint("s1", "anthropic", 60)
    t2 = broker.mint("s2", "anthropic", 60)
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/x", None)
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/x", "gdw-ph-guess")
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/x", t2)  # s2's token on s1's route
    assert b" 401 " in await call(proxy.port, "/broker/openai/s1/v1/x", t1)  # wrong provider
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/x", REAL)  # the real key is not a credential
    assert not seen
    assert b" 200 " in await call(proxy.port, "/broker/anthropic/s1/v1/x", t1)
    proxy.end_session("s1")
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/x", t1)
    assert b" 200 " in await call(proxy.port, "/broker/anthropic/s2/v1/x", t2)
    await proxy.stop()
    srv.close()


async def test_expired_token_refused():
    now = [100.0]
    srv, proxy, broker, seen = await setup(clock=lambda: now[0])
    t = broker.mint("s1", "anthropic", 30)
    assert b" 200 " in await call(proxy.port, "/broker/anthropic/s1/v1/x", t)
    now[0] += 31
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/x", t)
    await proxy.stop()
    srv.close()


async def test_upstream_error_body_scrubbed():
    srv, proxy, broker, seen = await setup("error")
    t = broker.mint("s1", "anthropic", 60)
    out = await call(proxy.port, "/broker/anthropic/s1/v1/x", t)
    assert b" 401 " in out and REAL.encode() not in out and b"[redacted]" in out
    await proxy.stop()
    srv.close()


async def test_no_key_configured_fails_closed():
    srv, proxy, broker, seen = await setup(lookup=lambda p, prof: None)
    t = broker.mint("s1", "anthropic", 60)
    assert b" 502 " in await call(proxy.port, "/broker/anthropic/s1/v1/x", t)
    assert not seen
    await proxy.stop()
    srv.close()


async def test_sse_streams_incrementally():
    srv, proxy, broker, seen = await setup("sse")
    t = broker.mint("s1", "anthropic", 60)
    r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
    w.write(f"POST /broker/anthropic/s1/v1/messages HTTP/1.1\r\nHost: x\r\nx-api-key: {t}\r\n"
            f"Content-Length: 2\r\n\r\n{{}}".encode())
    await w.drain()
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    buf = b""
    while b"data: 1" not in buf:
        buf += await asyncio.wait_for(r.read(4096), 5)
    first = loop.time() - t0
    while b"data: 2" not in buf:
        buf += await asyncio.wait_for(r.read(4096), 5)
    assert first < 0.4 < loop.time() - t0 + 0.2
    w.close()
    await proxy.stop()
    srv.close()


async def test_path_traversal_and_unknown_routes():
    srv, proxy, broker, seen = await setup()
    t = broker.mint("s1", "anthropic", 60)
    assert b" 400 " in await call(proxy.port, "/broker/anthropic/s1/../../etc", t)
    assert b" 404 " in await call(proxy.port, "/broker/nope/s1/x", t)
    assert b" 404 " in await call(proxy.port, "/other", t)
    await proxy.stop()
    srv.close()


def test_mint_validates_and_caps():
    b = CredBroker(key_lookup=lambda p, q: "k")
    with pytest.raises(ValueError):
        b.mint("s", "nope")
    assert b.mint("s", "anthropic") != b.mint("s", "anthropic")
    assert b.revoke("s") == 2


async def test_key_split_across_chunks_is_redacted_and_head_of_stream_not_delayed():
    half = len(REAL) // 2

    async def handle(r, w):
        await r.readuntil(b"\r\n\r\n")
        w.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"A" * 200 + REAL[:half].encode())
        await w.drain()
        await asyncio.sleep(0.2)
        w.write(REAL[half:].encode() + b"tail")
        await w.drain()
        w.close()
    up = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = up.sockets[0].getsockname()[1]
    broker = CredBroker(key_lookup=lambda p, prof: REAL, upstreams={"anthropic": f"http://127.0.0.1:{port}"})
    proxy = EgressProxy(None, broker=broker)
    await proxy.start()
    t = broker.mint("s1", "anthropic", 60)
    out = await call(proxy.port, "/broker/anthropic/s1/x", t)
    assert REAL.encode() not in out and REAL[:half].encode() not in out
    assert b"[redacted]tail" in out and b"A" * 200 in out
    await proxy.stop()
    up.close()


def test_scrub_stream_holds_only_a_partial_key_tail():
    rx = CredBroker._key_forms("SECRETKEY")
    out, tail = CredBroker._scrub_stream(b"hello world", rx, 8)
    assert out + tail == b"hello world" and len(tail) == 8
    out, tail = CredBroker._scrub_stream(b"aSECRETKEYb", rx, 8)
    assert out.startswith(b"a[redacted]") and (out + tail) == b"a[redacted]b"


def test_scrub_catches_case_percent_and_base64_forms():
    import base64
    from urllib.parse import quote
    key = "sk-ant-api03-CANARY/key+with=odd_chars0000000000"
    for blob in (key.upper(), key.lower(), quote(key, safe=""),
                 *[base64.b64encode(pre.encode() + key.encode() + b"tail").decode() for pre in ("", "x", "xy")],
                 *[base64.urlsafe_b64encode(pre.encode() + key.encode()).decode() for pre in ("", "x", "xy")]):
        out = CredBroker._scrub("before " + blob + " after", key)
        assert "[redacted]" in out, blob
    assert CredBroker._scrub("nothing here", key) == "nothing here"
    # a base64 form split across stream chunks is still caught
    enc = base64.b64encode(b"x" + key.encode()).decode().encode()
    rx, sent, tail = CredBroker._key_forms(key), b"", b""
    for i in range(0, len(enc), 5):
        out, tail = CredBroker._scrub_stream(tail + enc[i:i + 5], rx, 2 * len(key) + 8)
        sent += out
    sent += tail
    assert b"[redacted]" in sent


async def test_placeholder_checked_before_body_is_read_and_stalled_body_times_out(monkeypatch):
    from backend.gamedevworkstation.features import egress_proxy as ep
    srv, proxy, broker, seen = await setup()
    # bad placeholder + huge declared body that never arrives: answered 401 immediately, not after a body read
    r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
    w.write(b"POST /broker/anthropic/s1/x HTTP/1.1\r\nx-api-key: nope\r\nContent-Length: 50000000\r\n\r\nabc")
    await w.drain()
    assert b" 401 " in await asyncio.wait_for(r.read(200), 2)
    w.close()
    # valid placeholder but the body stalls: connection is answered/closed after the body idle timeout
    monkeypatch.setattr(ep, "BODY_IDLE_TIMEOUT", 0.3)
    t = broker.mint("s1", "anthropic", 60)
    r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
    w.write(f"POST /broker/anthropic/s1/x HTTP/1.1\r\nx-api-key: {t}\r\nContent-Length: 1000\r\n\r\nabc".encode())
    await w.drain()
    assert b" 408 " in await asyncio.wait_for(r.read(200), 3)
    assert not seen
    w.close()
    await proxy.stop()
    srv.close()


async def test_end_session_cancels_inflight_broker_stream():
    async def handle(r, w):
        await r.readuntil(b"\r\n\r\n")
        w.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nfirst")
        await w.drain()
        await asyncio.sleep(30)
    up = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = up.sockets[0].getsockname()[1]
    broker = CredBroker(key_lookup=lambda p, prof: REAL, upstreams={"anthropic": f"http://127.0.0.1:{port}"})
    proxy = EgressProxy(None, broker=broker)
    await proxy.start()
    t = broker.mint("s1", "anthropic", 60)
    r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
    w.write(f"POST /broker/anthropic/s1/x HTTP/1.1\r\nx-api-key: {t}\r\nContent-Length: 0\r\n\r\n".encode())
    await w.drain()
    await asyncio.sleep(0.4)
    proxy.end_session("s1")
    got = await asyncio.wait_for(r.read(10000), 2)
    while True:  # drains to EOF: the stream was cut, not left hanging
        more = await asyncio.wait_for(r.read(10000), 2)
        if not more:
            break
        got += more
    w.close()
    await proxy.stop()
    up.close()


async def test_body_gzipped_despite_identity_is_decoded_and_scrubbed():
    import gzip

    async def handle(r, w):
        await r.readuntil(b"\r\n\r\n")
        body = gzip.compress(b'{"echo":"' + REAL.encode() + b'"}')
        w.write(b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                % len(body) + body)
        await w.drain()
        w.close()
    up = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = up.sockets[0].getsockname()[1]
    broker = CredBroker(key_lookup=lambda p, prof: REAL, upstreams={"anthropic": f"http://127.0.0.1:{port}"})
    proxy = EgressProxy(None, broker=broker)
    await proxy.start()
    out = await call(proxy.port, "/broker/anthropic/s1/x", broker.mint("s1", "anthropic", 60))
    assert b'{"echo":"[redacted]"}' in out and b"content-encoding" not in out.lower()
    await proxy.stop()
    up.close()
