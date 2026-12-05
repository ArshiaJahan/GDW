"""The optional comfy-mcp built-in server ([comfy_mcp]). Nothing is launched: only executables are looked up."""
import os
import stat
from types import SimpleNamespace

from gamedevworkstation.features import comfy_mcp
from gamedevworkstation.tool_policy import load_policy


class FakeDB:
    def __init__(self):
        self.rows, self.kv = {}, {}

    def all(self, sql, params=()):
        return [{"name": n} for n in self.rows]

    def insert(self, table, row, *, replace=False):
        self.rows[row["name"]] = row

    def execute(self, sql, params=()):
        self.rows.pop(params[0], None)

    def kv_get(self, k, default=None):
        return self.kv.get(k, default)

    def kv_set(self, k, v):
        self.kv[k] = v


def app(tmp_path, monkeypatch, *, cfg=None, plug=None, tools=(), path=None):
    for name in tools:
        f = tmp_path / name
        f.write_text("#!/bin/sh\nexit 1\n")  # would fail loudly if anything ever ran it
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(tmp_path) if path is None else path)
    monkeypatch.delenv("COMFY_URL", raising=False)
    monkeypatch.setattr("gamedevworkstation.features.mcp_feature.COMMAND_FALLBACKS", {})
    return SimpleNamespace(config=SimpleNamespace(comfy_mcp=cfg or {}, comfyplug=plug or {}), db=FakeDB())


def test_off_by_default_not_offered(tmp_path, monkeypatch):
    a = app(tmp_path, monkeypatch, tools=["comfy-mcp"])
    assert comfy_mcp.server_row(a) is None
    assert comfy_mcp.sync(a)["enabled"] is False
    assert a.db.rows == {}


def test_on_with_comfy_mcp_on_path(tmp_path, monkeypatch):
    a = app(tmp_path, monkeypatch, cfg={"enabled": True, "env": {"X": "1"}},
            plug={"url": "http://10.0.0.5:8188/"}, tools=["comfy-mcp", "uvx"])
    st = comfy_mcp.sync(a)
    row = a.db.rows["comfy"]
    assert row["command"] == str(tmp_path / "comfy-mcp") and row["args"] == []
    assert row["env"] == {"COMFYUI_URL": "http://10.0.0.5:8188", "X": "1"}
    assert st["installed"] and st["via"] == "local" and st["url"] == "http://10.0.0.5:8188"
    assert "mcp__comfy__partner_generate" not in a.db.rows  # sanity: tools aren't rows


def test_url_override_and_uvx_fallback(tmp_path, monkeypatch):
    a = app(tmp_path, monkeypatch, cfg={"enabled": True, "url": "http://other:1"}, tools=["uvx"])
    row = comfy_mcp.server_row(a)
    assert row["command"] == str(tmp_path / "uvx") and row["args"] == ["comfy-mcp"]
    assert row["env"]["COMFYUI_URL"] == "http://other:1"
    assert comfy_mcp.status(a)["via"] == "uvx"


def test_unavailable_has_reason(tmp_path, monkeypatch):
    a = app(tmp_path, monkeypatch, cfg={"enabled": True})
    st = comfy_mcp.sync(a)
    assert not st["installed"] and "pip install comfy-mcp" in st["reason"]
    assert a.db.rows == {}


def test_turning_off_removes_only_our_server(tmp_path, monkeypatch):
    a = app(tmp_path, monkeypatch, cfg={"enabled": True}, tools=["comfy-mcp"])
    comfy_mcp.sync(a)
    assert "comfy" in a.db.rows
    a.config.comfy_mcp = {"enabled": False}
    comfy_mcp.sync(a)
    assert a.db.rows == {}
    a.db.rows["comfy"] = {"name": "comfy", "command": "mine"}  # the user's own server with that name
    a.config.comfy_mcp = {"enabled": True}
    comfy_mcp.sync(a)
    assert a.db.rows["comfy"]["command"] == "mine"


def test_policy_denies_risky_tools_by_default():
    p = load_policy()
    for agent in ("main", "claude_code"):
        for t in comfy_mcp.DENIED_TOOLS:
            assert not p.decide(agent, f"mcp__comfy__{t}").allowed, (agent, t)
        assert p.decide(agent, "mcp__comfy__run_workflow").allowed
        assert p.decide(agent, "mcp__comfy__search_models").allowed
    assert not p.decide("subagent", "mcp__comfy__run_workflow").allowed
