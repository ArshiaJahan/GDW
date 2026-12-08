"""Red team round 3, finding 8: the backend's API token never sits in its environment or arguments (any same-user
process, sandboxed agents included, can read both with KERN_PROCARGS2), and sandboxed agents may only reach the
MCP-only port, not the API."""
import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from gamedevworkstation import __main__ as m
from gamedevworkstation.config import data_dir
from gamedevworkstation.features import agent_launch, gdw_mcp
from gamedevworkstation.features import sandbox as sb


def test_token_read_from_stdin_then_stdin_closed(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("tok-123\nrest\n"))
    dup = []
    monkeypatch.setattr(os, "dup2", lambda a, b: dup.append(b))
    assert m._read_stdin_token() == "tok-123"
    assert dup == [0]  # stdin replaced by /dev/null
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert m._read_stdin_token() is None


def test_mcp_only_app_serves_nothing_but_mcp():
    calls = []

    async def handle(request):
        from starlette.responses import Response
        calls.append(request.url.path)
        return Response("ok")

    main = SimpleNamespace(state=SimpleNamespace(ws=SimpleNamespace(
        extensions={"claude_code": SimpleNamespace(mcp=SimpleNamespace(handle=handle))})))
    c = TestClient(m._mcp_only_app(main))
    assert c.post(gdw_mcp.PATH).text == "ok" and calls == [gdw_mcp.PATH]
    for path in ("/api/sessions", "/api/approvals/x", "/api/settings", "/"):
        assert c.get(path).status_code == 404 and c.post(path).status_code in (404, 405)


def test_mcp_url_and_sandbox_use_the_mcp_port(tmp_path, monkeypatch):
    monkeypatch.setattr(sb, "available", lambda: (True, "ok"))
    proj = tmp_path / "proj"
    proj.mkdir()

    class Proxy:
        port = 4100
        local_allow_ports: set = set()

        def env_for(self, sid):
            return {}

    proxy = Proxy()
    app = SimpleNamespace(config=SimpleNamespace(sandbox={"enabled": True, "network_proxy": True},
                                                 egress_proxy={"broker": False}, trash={"enabled": False}),
                          db=SimpleNamespace(all=lambda *a, **k: []),
                          worktrees_root=lambda sid: data_dir() / "worktrees" / sid,
                          egress_proxy=proxy, listen_port=8765, mcp_port=50123)
    assert gdw_mcp.GdwMcp.url(SimpleNamespace(app=app)) == f"http://127.0.0.1:50123{gdw_mcp.PATH}"
    text = agent_launch.prepare(app, "s1", proj).profile.read_text()
    assert '(remote ip "localhost:50123")' in text and '(remote ip "localhost:8765")' not in text
    assert 50123 in proxy.local_allow_ports and 8765 not in proxy.local_allow_ports


def test_app_passes_token_on_stdin_not_env():
    rs = (Path(__file__).resolve().parents[1] / "src-tauri" / "src" / "lib.rs").read_text()
    body = rs[rs.index("fn spawn_backend"):rs.index("fn terminate")]
    assert '"--token-stdin"' in body and "Stdio::piped()" in body and 'env_remove("GDW_TOKEN")' in body
    assert 'cmd.env("GDW_TOKEN"' not in body


def test_runtime_file_with_the_token_is_hidden_from_agents():
    assert "runtime.json" in agent_launch.DATA_PRIVATE


def test_bundled_certificates_used_unless_set(monkeypatch):
    import certifi
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    m._use_bundled_certificates()
    assert os.environ["SSL_CERT_FILE"] == certifi.where()
    monkeypatch.setenv("SSL_CERT_FILE", "/mine.pem")
    m._use_bundled_certificates()
    assert os.environ["SSL_CERT_FILE"] == "/mine.pem"


def test_status_check_reads_keys_off_the_event_loop(monkeypatch):
    import asyncio
    import threading
    from gamedevworkstation import config

    main = threading.get_ident()
    seen = []

    class KR:
        def get_password(self, service, account):
            seen.append(threading.get_ident() != main)
            return "k-" + account

    monkeypatch.delenv("GDW_NO_KEYCHAIN", raising=False)
    monkeypatch.setitem(__import__("sys").modules, "keyring", KR())
    config.forget_cached_key()
    asyncio.run(config.warm_keys([("anthropic", "default")]))
    assert seen == [True]  # read on a worker thread
    assert config.get_key("anthropic", "default") == "k-anthropic:default" and seen == [True]  # then from the cache
    config.forget_cached_key("anthropic:default")
    assert config.get_key("anthropic", "default") == "k-anthropic:default" and len(seen) == 2
    config.forget_cached_key()
