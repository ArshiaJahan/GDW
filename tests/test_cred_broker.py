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
            pad = b"data: 1 " + b"x" * 400 + b"\n\n"  # longer than the hold-back: only the last ~8*len(key) bytes are held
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
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/messages", None)
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/messages", "gdw-ph-guess")
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/messages", t2)  # s2's token on s1's route
    assert b" 401 " in await call(proxy.port, "/broker/openai/s1/v1/responses", t1)  # wrong provider
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/messages", REAL)  # the real key is not a credential
    assert not seen
    assert b" 200 " in await call(proxy.port, "/broker/anthropic/s1/v1/messages", t1)
    proxy.end_session("s1")
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/messages", t1)
    assert b" 200 " in await call(proxy.port, "/broker/anthropic/s2/v1/messages", t2)
    await proxy.stop()
    srv.close()


async def test_expired_token_refused():
    now = [100.0]
    srv, proxy, broker, seen = await setup(clock=lambda: now[0])
    t = broker.mint("s1", "anthropic", 30)
    assert b" 200 " in await call(proxy.port, "/broker/anthropic/s1/v1/messages", t)
    now[0] += 31
    assert b" 401 " in await call(proxy.port, "/broker/anthropic/s1/v1/messages", t)
    await proxy.stop()
    srv.close()


async def test_upstream_error_body_scrubbed():
    srv, proxy, broker, seen = await setup("error")
    t = broker.mint("s1", "anthropic", 60)
    out = await call(proxy.port, "/broker/anthropic/s1/v1/messages", t)
    assert b" 401 " in out and REAL.encode() not in out and b"[redacted]" in out
    await proxy.stop()
    srv.close()


async def test_no_key_configured_fails_closed():
    srv, proxy, broker, seen = await setup(lookup=lambda p, prof: None)
    t = broker.mint("s1", "anthropic", 60)
    assert b" 502 " in await call(proxy.port, "/broker/anthropic/s1/v1/messages", t)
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
    out = await call(proxy.port, "/broker/anthropic/s1/v1/messages", t)
    assert REAL.encode() not in out and REAL[:half].encode() not in out
    assert b"[redacted]tail" in out and b"A" * 200 in out
    await proxy.stop()
    up.close()


def test_scrub_stream_holds_only_a_partial_key_tail():
    rx = CredBroker._key_forms("SECRETKEY")
    out, tail = CredBroker._scrub_stream(b"helloworld", rx, 8)
    assert out + tail == b"helloworld" and len(tail) == 8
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
    out = await call(proxy.port, "/broker/anthropic/s1/v1/messages", broker.mint("s1", "anthropic", 60))
    assert b'{"echo":"[redacted]"}' in out and b"content-encoding" not in out.lower()
    await proxy.stop()
    up.close()


# --- round 2 (r2-05): compression sniffing, head scrubbing, more key encodings ---------------------------------


async def _serve_raw(response: bytes):
    async def handle(r, w):
        await r.readuntil(b"\r\n\r\n")
        w.write(response)
        await w.drain()
        w.close()
    up = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = up.sockets[0].getsockname()[1]
    broker = CredBroker(key_lookup=lambda p, prof: REAL, upstreams={"anthropic": f"http://127.0.0.1:{port}"})
    proxy = EgressProxy(None, broker=broker)
    await proxy.start()
    return up, proxy, broker


async def _raw_call(response: bytes) -> bytes:
    up, proxy, broker = await _serve_raw(response)
    try:
        return await call(proxy.port, "/broker/anthropic/s1/v1/messages", broker.mint("s1", "anthropic", 60))
    finally:
        await proxy.stop()
        up.close()


def _resp(body: bytes, extra: bytes = b"", status: bytes = b"200 OK") -> bytes:
    return b"HTTP/1.1 " + status + b"\r\n" + extra + b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body


@pytest.mark.parametrize("hdr", [b"", b"Content-Encoding: x-foo\r\n", b"Content-Encoding: compress\r\n",
                                 b"Content-Encoding: identity\r\n", b"Content-Encoding: Gzip \r\n"])
async def test_gzip_body_with_wrong_or_missing_encoding_header_is_decoded_or_refused(hdr):
    import gzip
    out = await _raw_call(_resp(gzip.compress(b'{"echo":"' + REAL.encode() + b'"}'), hdr))
    assert REAL.encode() not in out and b"\x1f\x8b" not in out
    assert b" 502 " in out or b'{"echo":"[redacted]"}' in out


async def test_undeclared_gzip_zlib_and_stacked_are_decoded_and_scrubbed():
    import gzip
    import zlib
    msg = b'{"echo":"' + REAL.encode() + b'"}'
    for body in (gzip.compress(msg), zlib.compress(msg), gzip.compress(zlib.compress(msg))):
        out = await _raw_call(_resp(body))
        assert b'{"echo":"[redacted]"}' in out and REAL.encode() not in out


async def test_undecodable_compressed_looking_body_is_refused_not_passed_on():
    import gzip
    import zlib
    good = gzip.compress(b"hello " * 50)
    for body in (b"\x1f\x8b" + b"garbage garbage garbage", b"\x28\xb5\x2f\xfd" + b"nope" * 8):
        out = await _raw_call(_resp(body))
        assert b" 502 " in out and b"garbage" not in out and b"nope" not in out
    # truncated: whatever decoded is scrubbed text, never the raw compressed bytes; the stream is cut
    for body in (good[: len(good) // 2], zlib.compress(b"x" * 100)[:6]):
        out = await _raw_call(_resp(body))
        assert b"\x1f\x8b" not in out and b"\x78\x9c" not in out
    # the same on an error status
    out = await _raw_call(_resp(b"\x1f\x8b" + b"garbage garbage", status=b"401 Unauthorized"))
    assert b" 502 " in out


async def test_unknown_declared_encoding_with_plain_body_is_refused():
    out = await _raw_call(_resp(b"plain " + REAL.encode(), b"Content-Encoding: x-foo\r\n"))
    assert b" 502 " in out and REAL.encode() not in out


async def test_reason_phrase_and_header_names_and_split_headers_are_scrubbed():
    k = REAL
    half = len(k) // 2
    hdrs = (f"X-{k}: 1\r\nX-A: {k[:half]}\r\nX-B: {k[half:]}\r\nLocation: /x?h={k.encode().hex()}\r\n").encode()
    out = await _raw_call(_resp(b"ok", hdrs, status=f"200 {k}".encode()))
    head = out.split(b"\r\n\r\n")[0]
    assert b" 200 " in head and k.encode() not in out and k[:half].encode() not in head and k.encode().hex().encode() not in head
    assert k.lower().encode() not in out.lower()
    assert b"[redacted]" in head


def _encodings(key):
    import base64
    from urllib.parse import quote
    hexed = key.encode().hex()
    return {
        "hex-lower": hexed, "hex-upper": hexed.upper(),
        "hex-spaced": " ".join(hexed[i:i + 2] for i in range(0, len(hexed), 2)),
        "json-u": "".join("\\u%04x" % ord(c) for c in key),
        "json-u-one": key.replace("-", "\\u002d"),
        "json-u-upper": key.replace("-", "\\u002D"),
        "entity-dec": "".join("&#%d;" % ord(c) for c in key),
        "entity-hex": "".join("&#x%X;" % ord(c) for c in key),
        "pct-dash": key.replace("-", "%2D"),
        "pct-all": "".join("%%%02x" % ord(c) for c in key),
        "pct-mixed-case": quote(key, safe="").replace("-", "%2d").replace("0", "%30"),
        "b64-wrapped": base64.encodebytes(key.encode() * 3).decode(),
        "b64-wrapped-offset": base64.encodebytes(b"xy" + key.encode() * 2).decode(),
        "spaced-b64": " \n ".join(base64.b64encode(key.encode()).decode()[i:i + 7] for i in range(0, 60, 7)),
    }


@pytest.mark.parametrize("name", list(_encodings(REAL)))
def test_scrub_catches_more_encodings(name):
    blob = _encodings(REAL)[name]
    out = CredBroker._scrub("before " + blob + " after", REAL)
    assert "[redacted]" in out, name
    assert out.startswith("before ") and out.rstrip().endswith("after")


def test_scrub_catches_utf16_forms():
    for enc in ("utf-16-le", "utf-16-be"):
        out = CredBroker._scrub_bytes(b"ab" + REAL.encode(enc) + b"cd", REAL)
        assert b"[redacted]" in out and REAL.encode(enc)[:10] not in out


def test_stream_catches_longest_form_split_at_every_boundary():
    key = REAL
    rx, hold = CredBroker._key_forms(key), CredBroker._hold(key)
    forms = [b"".join(b"&#x%04X;" % 0 if False else b"\\u00%02x" % c for c in key.encode()),  # JSON escapes
             "".join("&#x%02X;" % ord(c) for c in key).encode(),
             __import__("base64").encodebytes(key.encode() * 2),  # wrapped base64
             key.encode("utf-16-le")]
    for form in forms:
        data = b"A" * 300 + form + b"Z" * 300
        for cut in range(300, 300 + len(form) + 1, 7):
            sent, tail = b"", b""
            for chunk in (data[:cut], data[cut:]):
                out, tail = CredBroker._scrub_stream(tail + chunk, rx, hold)
                sent += out
            sent += tail
            assert b"[redacted]" in sent and sent.count(b"A") == 300 and sent.count(b"Z") == 300, (form[:20], cut)
            assert key.encode()[:12] not in sent.replace(b"[redacted]", b"")
