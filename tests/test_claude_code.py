"""Claude Code sessions (harness claude_code) against a fake `claude` (tests/fixtures/fake_claude.py).

The backend runs for real (uvicorn on a free 127.0.0.1 port) because the fake CLI calls
GameDevWorkstation's MCP server over HTTP, as the real CLI does. Nothing here runs the real `claude`
or touches ~/.claude, the Keychain or the real data dir (conftest isolates GDW_HOME; HOME is a
temp folder too)."""
import asyncio
import base64
import errno
import json
import os
import shlex
import signal
import socket
import stat
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import uvicorn

from gamedevworkstation.app import AppState
from gamedevworkstation.config import data_dir, get_config
from gamedevworkstation.core.types import Message, TextBlock, Usage
from gamedevworkstation.features import claude_code as ccm
from gamedevworkstation.features.claude_cli import LOGIN_HINT, child_env
from gamedevworkstation.server import create_app

FAKE = Path(__file__).parent / "fixtures" / "fake_claude.py"
STREAM = Path(__file__).parent / "fixtures" / "claude_stream"  # redacted real captures
H = {"Authorization": "Bearer t"}
LEAKY = {"ANTHROPIC_API_KEY": "sk-ant-must-not-leak", "ANTHROPIC_AUTH_TOKEN": "tok-must-not-leak",
         "ANTHROPIC_BASE_URL": "https://proxy.invalid", "ANTHROPIC_API_KEY_WORK": "sk-ant-profile",
         "CLAUDE_CONFIG_DIR": "/nonexistent/claude-config", "CLAUDE_CODE_USE_BEDROCK": "1",
         "CLAUDE_CODE_USE_VERTEX": "1", "CLAUDE_CODE_OAUTH_TOKEN": "oauth-must-not-leak",
         "OPENAI_API_KEY": "sk-openai-must-not-leak", "GDW_KEY_ANTHROPIC_WORK": "private",
         "GDW_KEY_OPENAI_X": "private", "GDW_TOKEN": "private", "FOO_SECRET": "private"}


def _free_port() -> int:
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        return so.getsockname()[1]


class Live:
    def __init__(self, tmp: Path, exe: Path, log: Path):
        self.tmp, self.exe, self.log = tmp, exe, log
        self.db = tmp / "cc.db"
        self.server: uvicorn.Server | None = None
        self.thread: threading.Thread | None = None
        self.S: AppState | None = None
        self.c: httpx.Client | None = None

    def start(self) -> "Live":
        S = AppState(db_path=self.db)
        S.config.claude_code["cli_path"] = str(self.exe)
        port = _free_port()
        S.listen_port = port
        app = create_app("t", S)
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                                    lifespan="on"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(200):
            if self.server.started:
                break
            time.sleep(0.02)
        self.S, self.port = S, port
        self.c = httpx.Client(base_url=f"http://127.0.0.1:{port}", headers=H, timeout=30)
        return self

    def stop(self) -> None:
        if self.server:
            self.server.should_exit = True
            self.thread.join(15)  # type: ignore[union-attr]
        if self.c:
            self.c.close()

    # ------------------------------------------------------------ helpers

    def session(self, folder: Path, mode: str = "ask", **extra) -> str:
        r = self.c.post("/api/sessions", json={"folder": str(folder), "mode": mode, "harness": "claude_code",
                                               "model": "claude-sonnet-5-5", **extra})
        assert r.status_code == 200, r.text
        assert r.json()["harness"] == "claude_code"
        return r.json()["id"]

    def send(self, sid: str, text: str) -> None:
        r = self.c.post(f"/api/sessions/{sid}/messages", json={"text": text})
        assert r.status_code == 200, r.text

    def get(self, sid: str) -> dict:
        return self.c.get(f"/api/sessions/{sid}").json()

    def wait_idle(self, sid: str, timeout: float = 30) -> None:
        end = time.time() + timeout
        while time.time() < end:
            if not self.get(sid)["running"]:
                return
            time.sleep(0.05)
        raise TimeoutError("session still running")

    def msgs(self, sid: str) -> list[dict]:
        return self.c.get(f"/api/sessions/{sid}/messages").json()

    def entries(self) -> list[dict]:
        return [json.loads(x) for x in self.log.read_text().splitlines()] if self.log.exists() else []

    def starts(self) -> list[dict]:
        return [e for e in self.entries() if "argv" in e]

    def events(self, kind: str) -> list[dict]:
        return [e for e in self.entries() if e.get("event") == kind]

    def wait_for(self, fn, timeout: float = 20):
        end = time.time() + timeout
        while time.time() < end:
            if v := fn():
                return v
            time.sleep(0.05)
        raise TimeoutError

    def pending(self, sid: str) -> list[dict]:
        return self.c.get("/api/approvals", params={"session_id": sid}).json()


@pytest.fixture
def live(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    exe = bindir / "claude"
    exe.write_text(f"#!{sys.executable}\n" + FAKE.read_text())
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "claude.log"
    (tmp_path / "state").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home-dir"))  # nothing may reach the real ~/.claude
    home = tmp_path / "home-dir"
    home.mkdir()
    (home / "fake_claude.json").write_text(json.dumps({"log": str(log), "state": str(tmp_path / "state"),
                                                       "fixtures": str(STREAM)}))
    for k, v in LEAKY.items():
        monkeypatch.setenv(k, v)
    lv = Live(tmp_path, exe, log).start()
    yield lv
    lv.stop()


def _opt(argv: list[str], name: str) -> str | None:
    for i, a in enumerate(argv):
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
        if a == name:
            return argv[i + 1]
    return None


def _project(tmp_path: Path) -> Path:
    p = tmp_path / "proj"
    p.mkdir(exist_ok=True)
    return p


# ---------------------------------------------------------------- the turn


def test_turn_flags_env_and_event_mapping(live, tmp_path):
    folder = _project(tmp_path)
    sid = live.session(folder)
    live.send(sid, "hello")
    live.wait_idle(sid)
    msgs = live.msgs(sid)
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    reply = msgs[-1]
    assert reply["content"][0]["text"] == "Hello from fake claude (turn 1)."
    assert reply["meta"]["harness"] == "claude_code" and reply["meta"]["billing"] == "subscription"
    # The streamed message (message.started + deltas) and the stored one share an id.
    started = live.S.db.all("SELECT data FROM events WHERE session_id=? AND type='message.started'", [sid])
    assert reply["id"] in [json.loads(r["data"])["id"] for r in started]

    (start,) = live.starts()
    argv, env = start["argv"], start["env"]
    for flag in ("-p", "--verbose", "--include-partial-messages", "--strict-mcp-config"):
        assert flag in argv
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    s = live.get(sid)
    assert _opt(argv, "--session-id") == s["settings"]["claude_code_session"]
    assert _opt(argv, "--resume") is None
    assert _opt(argv, "--model") == "claude-sonnet-5-5"
    assert _opt(argv, "--permission-mode") == "manual"
    assert _opt(argv, "--permission-prompt-tool") == "mcp__gdw__approve"
    assert _opt(argv, "--setting-sources") == "" and "--safe-mode" not in argv  # safe mode drops --mcp-config
    assert _opt(argv, "--append-system-prompt").startswith("You are running inside GameDevWorkstation")
    assert _opt(argv, "--add-dir") == str(live.S.worktrees_root(sid))
    assert "--bare" not in argv and not any("dangerously" in a for a in argv)
    assert not any(a.split("=", 1)[-1] in ccm.FORBIDDEN_MODES for a in argv if a.startswith("--permission-mode"))
    assert start["cwd"] == str(folder.resolve())
    cfg = Path(_opt(argv, "--mcp-config"))
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    server = json.loads(cfg.read_text())["mcpServers"]["gdw"]
    assert server["type"] == "http" and server["url"] == f"http://127.0.0.1:{live.port}/mcp/gdw"
    assert server["headers"]["Authorization"].startswith("Bearer ") and "Bearer t" != server["headers"]["Authorization"]
    # A batch Unity run or an unanswered approval card is silent for minutes; the CLI's 300 s idle limit
    # must not abort the call while the work carries on.
    assert server["timeout"] >= 3600 * 1000
    # Subscription auth only: no key, token, base URL, cloud switch or config dir reaches the CLI.
    for k in LEAKY:
        assert k not in env, k
    assert env["MCP_TOOL_TIMEOUT"].isdigit()
    for e in live.entries():
        if "auth_status_env" in e:
            assert not any(k in e["auth_status_env"] for k in LEAKY)
    # The PreToolUse hook was registered through the control protocol before the first message.
    (init,) = [e for e in live.events("control_request") if e["subtype"] == "initialize"]
    assert init["request"]["hooks"]["PreToolUse"][0]["hookCallbackIds"] == [ccm.HOOK_ID]

    # A second turn goes to the same long-lived process.
    live.send(sid, "hello again")
    live.wait_idle(sid)
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Hello from fake claude (turn 2)."
    assert len(live.starts()) == 1
    jobs = live.c.get("/api/jobs", params={"session_id": sid}).json()
    assert [j["status"] for j in jobs if j["kind"] == "claude_code"] == ["done", "done"]
    info = live.c.get(f"/api/claude-code/sessions/{sid}").json()
    assert info["resume_command"] == f"cd {shlex.quote(str(folder))} && claude --resume {s['settings']['claude_code_session']}"


def test_child_env_strips_every_auth_override():
    env = child_env({**LEAKY, "PATH": "/bin", "HOME": "/Users/x", "ANTHROPIC_MODEL": "x",
                     "ANTHROPIC_VERTEX_PROJECT_ID": "p", "CLAUDE_CODE_USE_FOUNDRY": "1",
                     "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1", "AWS_BEARER_TOKEN_BEDROCK": "b", "CLAUDECODE": "1"})
    assert set(env) == {"PATH", "HOME", "MCP_TOOL_TIMEOUT"}


def test_never_forbidden_modes(tmp_path, monkeypatch):
    base = dict(session_id="00000000-0000-0000-0000-000000000000", resume=None, model="m", effort="high",
                mcp_config=tmp_path / "m.json", add_dirs=[], system_prompt=None, setting_sources="",
                strict_mcp=True)
    for mode in ("ask", "accept_edits", "plan", "auto", "bogus"):
        argv = ccm.build_argv("claude", mode=mode, **base)
        pm = _opt(argv, "--permission-mode")
        assert pm in ("manual", "acceptEdits", "plan", "auto") and pm not in ccm.FORBIDDEN_MODES
        assert not any(f in argv for f in ccm.FORBIDDEN_FLAGS)
    assert set(ccm.CLI_MODE.values()).isdisjoint(ccm.FORBIDDEN_MODES)
    assert ccm.FORBIDDEN_MODES == {"bypassPermissions", "dontAsk"} and ccm.CLI_MODE["auto"] == "auto"
    for bad in ccm.FORBIDDEN_MODES:  # even if the mapping were changed, the builder refuses
        monkeypatch.setitem(ccm.CLI_MODE, "ask", bad)
        with pytest.raises(ValueError):
            ccm.build_argv("claude", mode="ask", **base)
    assert _opt(ccm.build_argv("claude", mode="plan", **{**base, "effort": "none"}), "--effort") is None


# ----------------------------------------------------- usage and limits


def test_usage_is_subscription_and_not_counted(live, tmp_path):
    S = live.S
    S.config.limits["global_daily_usd"] = 0.005  # below one turn's estimate
    S.config.limits["session_usd"] = 0.005
    sid = live.session(_project(tmp_path))
    live.send(sid, "hello")
    live.wait_idle(sid)
    live.send(sid, "hello")
    live.wait_idle(sid)
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Hello from fake claude (turn 2)."  # never paused
    rows = S.db.all("SELECT * FROM usage_records WHERE session_id=? ORDER BY ts", [sid])
    assert len(rows) == 2
    for r in rows:  # per-turn deltas of the CLI's cumulative totals
        assert (r["provider"], r["billing"], r["role"]) == ("anthropic", "subscription", "main")
        assert (r["input_tokens"], r["output_tokens"]) == (1000, 800)
        assert r["cost_usd"] == pytest.approx(0.01)
    assert S.usage.spent_today() == 0 and S.usage.spent_session(sid) == 0
    S.usage.check(sid)  # no BudgetExceeded
    assert S.usage.headroom(sid) == pytest.approx(0.005)
    models = live.c.get("/api/usage/models").json()
    (card,) = [m for m in models if m["billing"] == "subscription"]
    assert card["display_name"].startswith("Claude subscription (estimated)") and card["cost"] == pytest.approx(0.02)
    sav = live.c.get("/api/usage/savings").json()
    assert sav["actual"] == 0 and sav["subscription_estimated"] == pytest.approx(0.02)
    per = live.c.get(f"/api/usage/session/{sid}").json()
    assert per["total_cost"] == 0 and per["subscription_estimated"] == pytest.approx(0.02)


# ------------------------------------------------------------ lifecycle


def test_resume_after_restart_and_after_the_process_died(live, tmp_path):
    folder = _project(tmp_path)
    sid = live.session(folder)
    live.send(sid, "hello")
    live.wait_idle(sid)
    first = live.get(sid)["settings"]["claude_code_session"]
    live.stop()  # the app quits: its claude process goes with it
    live.start()  # same database
    live.send(sid, "hello after restart")
    live.wait_idle(sid)
    second = live.starts()[-1]["argv"]
    assert _opt(second, "--resume") == first and _opt(second, "--session-id") is None
    assert _opt(second, "--mcp-config") and _opt(second, "--add-dir")  # not restored on resume: passed again
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Hello from fake claude (turn 2)."
    # The process exits between turns: the next turn resumes it.
    live.send(sid, "hello then exit")
    live.wait_idle(sid)
    live.wait_for(lambda: sid not in live.S.extensions["claude_code"].procs)
    live.send(sid, "hello")
    live.wait_idle(sid)
    assert len(live.starts()) == 3 and _opt(live.starts()[-1]["argv"], "--resume") == first
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Hello from fake claude (turn 4)."


def test_failed_resume_starts_fresh_with_a_recap(live, tmp_path):
    sid = live.session(_project(tmp_path))
    live.send(sid, "hello")
    live.wait_idle(sid)
    old = live.get(sid)["settings"]["claude_code_session"]
    live.stop()
    (tmp_path / "state" / f"{old}.json").unlink()  # the CLI's transcript is gone (30-day cleanup)
    live.start()
    live.send(sid, "hello")
    live.wait_idle(sid)
    a, b = live.starts()[-2:]
    assert _opt(a["argv"], "--resume") == old
    new = _opt(b["argv"], "--session-id")
    assert new and new != old and live.get(sid)["settings"]["claude_code_session"] == new
    assert live.events("user")[-1]["text"].startswith("Earlier in this conversation:")
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Hello from fake claude (turn 1)."


def test_cancel_interrupts_and_keeps_the_process(live, tmp_path):
    sid = live.session(_project(tmp_path))
    live.send(sid, "slow")
    live.wait_for(lambda: live.events("user"))
    assert live.c.post(f"/api/sessions/{sid}/stop").json()["stopped"]
    live.wait_idle(sid)
    live.wait_for(lambda: live.events("interrupted"))
    assert live.events("interrupted")[-1]["how"] == "yes"
    assert any(e["subtype"] == "interrupt" for e in live.events("control_request"))
    jobs = [j for j in live.c.get("/api/jobs", params={"session_id": sid}).json() if j["kind"] == "claude_code"]
    assert jobs[0]["status"] == "cancelled"
    assert not [m for m in live.msgs(sid) if m["meta"].get("error_kind") == "harness"]  # a Stop is no error
    live.send(sid, "hello")
    live.wait_idle(sid)
    assert live.msgs(sid)[-1]["content"][0]["text"].startswith("Hello from fake claude")
    assert len(live.starts()) == 1  # the same process answered


def test_session_delete_kills_the_process(live, tmp_path):
    sid = live.session(_project(tmp_path))
    live.send(sid, "hello")
    live.wait_idle(sid)
    cc = live.S.extensions["claude_code"]
    proc = cc.procs[sid]
    assert live.c.delete(f"/api/sessions/{sid}").status_code == 200
    live.wait_for(lambda: proc.proc.returncode is not None)
    assert sid not in cc.procs and not proc.mcp_file.exists()


# --------------------------------------------------------- GDW tools via MCP


def test_gdw_tool_over_mcp(live, tmp_path):
    sid = live.session(_project(tmp_path))
    live.send(sid, "tool")
    live.wait_idle(sid)
    names = live.events("tools_list")[-1]["names"]
    assert {"task_boards", "task_search", "list_items", "read_skill", "approve"} <= set(names)
    assert not {"run_command", "read_file", "write_file", "spawn_subagent", "web_search", "web_fetch"} & set(names)
    out = live.events("tool_result")[-1]["result"]["result"]
    assert not out["isError"] and "Game" in out["content"][0]["text"]
    msgs = live.msgs(sid)
    uses = [b for m in msgs for b in m["content"] if b["type"] == "tool_use"]
    assert uses[0]["name"] == "ToolSearch" and uses[1]["name"] == "mcp__gdw__task_boards"
    results = {b["tool_use_id"]: b for m in msgs if m["meta"].get("tool_results") for b in m["content"]}
    assert "Game" in json.dumps(results["toolu_1"]) and "[loaded mcp__gdw__task_boards]" in json.dumps(results["toolu_ts"])
    assert msgs[-1]["content"][0]["text"] == "Boards listed."
    # GDW's hook: no say on ToolSearch (the CLI's rules), allow on its own MCP tool.
    hooks = {e["tool"]: e["response"]["response"] for e in live.events("hook")}
    assert hooks["ToolSearch"] == {} and hooks["mcp__gdw__task_boards"]["hookSpecificOutput"]["permissionDecision"] == "allow"
    # The MCP handshake the real CLI does at start (mcp_handshake.jsonl) works against GDW's server.
    seen = {x.get("method"): x for x in live.events("mcp_handshake")[-1]["seen"]}
    assert seen["server/discover"]["reply"]["error"]["code"] == -32601  # the CLI then falls back to initialize
    assert seen["initialize"]["reply"]["result"]["protocolVersion"] == "2025-11-25"
    assert seen["notifications/initialized"]["status"] == 202 and seen["GET"]["status"] == 405
    assert any(t["name"] == "approve" for t in seen["tools/list"]["reply"]["result"]["tools"])


def test_mcp_endpoint_security(live, tmp_path):
    sid = live.session(_project(tmp_path))
    tok = live.S.extensions["claude_code"].mcp.issue(sid)
    url = f"http://127.0.0.1:{live.port}/mcp/gdw"
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    with httpx.Client(timeout=10) as h:
        assert h.post(url, json=body).status_code == 401
        assert h.post(url, json=body, headers={"Authorization": "Bearer t"}).status_code == 401  # not the app token
        assert h.post(url, json=body, headers={"Authorization": "Bearer nope"}).status_code == 401
        good = {"Authorization": f"Bearer {tok}"}
        assert h.post(url, json=body, headers={**good, "Host": "evil.example:80"}).status_code == 403
        assert h.post(url, json=body, headers={**good, "Origin": "https://evil.example"}).status_code == 403
        assert h.get(url, headers=good).status_code == 405
        r = h.post(url, json=body, headers=good)
        assert r.status_code == 200 and any(t["name"] == "approve" for t in r.json()["result"]["tools"])
        assert h.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=good).status_code == 202
        live.S.extensions["claude_code"].mcp.revoke(sid)
        assert h.post(url, json=body, headers=good).status_code == 401


def test_gdw_tools_keep_plan_mode(live, tmp_path):
    """A GDW tool called through MCP runs with the session's ToolContext: Plan only mode refuses writes."""
    sid = live.session(_project(tmp_path), mode="plan")
    tok = live.S.extensions["claude_code"].mcp.issue(sid)
    call = {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": "task_create", "arguments": {"title": "From Claude Code"}}}
    r = httpx.post(f"http://127.0.0.1:{live.port}/mcp/gdw", json=call, headers={"Authorization": f"Bearer {tok}"})
    res = r.json()["result"]
    assert res["isError"] and "Plan only mode" in res["content"][0]["text"]
    assert not live.S.db.all("SELECT 1 FROM board_tasks WHERE title='From Claude Code'")
    call["params"]["name"] = "run_command"  # not offered: Claude Code has its own shell
    res = httpx.post(f"http://127.0.0.1:{live.port}/mcp/gdw", json=call, headers={"Authorization": f"Bearer {tok}"}).json()
    assert res["result"]["isError"] and "not available" in res["result"]["content"][0]["text"]


def test_usage_billing_column_migrates(tmp_path):
    import sqlite3

    from gamedevworkstation.db import DB

    db = DB(tmp_path / "old.db")
    with sqlite3.connect(tmp_path / "old.db") as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(usage_records)")}
    assert "billing" in cols
    S = AppState(db_path=tmp_path / "old.db")
    from gamedevworkstation.core.types import Usage

    row = S.usage.record(provider="anthropic", model="m", usage=Usage(cost_usd=1.0))
    assert row["billing"] == "api" and S.usage.spent_today() == 1.0
    del db


def test_mcp_server_speaks_mcp(live, tmp_path):
    """The MCP SDK's own client can initialize, list and call tools on the server."""
    import asyncio

    from mcp import ClientSession
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    sid = live.session(_project(tmp_path))
    tok = live.S.extensions["claude_code"].mcp.issue(sid)

    async def go():
        client = create_mcp_http_client(headers={"Authorization": f"Bearer {tok}"})
        async with streamable_http_client(f"http://127.0.0.1:{live.port}/mcp/gdw", http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                res = await session.call_tool("task_boards", {})
                return [t.name for t in tools], res

    names, res = asyncio.run(go())
    assert "task_boards" in names and "approve" in names
    assert not res.is_error and "Game" in res.content[0].text


# ------------------------------------------------------- approvals and modes


def _answer(live, sid, decision):
    (card,) = live.wait_for(lambda: live.pending(sid))
    live.c.post(f"/api/approvals/{card['id']}", json={"decision": decision})
    return card


def test_permission_prompt_shows_a_card_and_relays_the_decision(live, tmp_path):
    """Bash in Ask mode: GDW's PreToolUse hook shows the command card and answers with its decision."""
    sid = live.session(_project(tmp_path))
    live.send(sid, "prompt")
    card = _answer(live, sid, "approve")
    assert card["kind"] == "command" and card["payload"]["command"] == "touch hi.txt"
    live.wait_idle(sid)
    out = live.events("hook")[-1]["response"]["response"]["hookSpecificOutput"]
    assert out == {"hookEventName": "PreToolUse", "permissionDecision": "allow"}
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Permission: allow (hook)"
    live.send(sid, "prompt again")
    _answer(live, sid, "deny")
    live.wait_idle(sid)
    out = live.events("hook")[-1]["response"]["response"]["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and out["permissionDecisionReason"] == "The user declined."
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Permission: deny (hook)"
    assert not live.events("decision")  # the hook decided: the prompt tool wasn't needed


def test_permission_prompt_tool_without_the_hook(live, tmp_path):
    """With the hook off, a prompt reaches mcp__gdw__approve ({tool_name, input, tool_use_id}) [live shape]."""
    live.S.config.claude_code["pre_tool_hook"] = False
    sid = live.session(_project(tmp_path))
    live.send(sid, "prompt")
    card = _answer(live, sid, "approve")
    assert card["kind"] == "command" and card["payload"]["command"] == "touch hi.txt"
    live.wait_idle(sid)
    inp = {"command": "touch hi.txt", "description": "Create hi.txt"}
    assert live.events("decision")[-1]["decision"] == {"behavior": "allow", "updatedInput": inp}
    assert live.events("ran")[-1]["input"] == inp
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Permission: allow (prompt_tool)"
    live.send(sid, "prompt again")
    _answer(live, sid, "deny")
    live.wait_idle(sid)
    assert live.events("decision")[-1]["decision"] == {"behavior": "deny", "message": "The user declined."}
    assert not [e for e in live.events("control_request") if e["subtype"] == "initialize" and e["request"].get("hooks")]


def test_plan_mode_plan_file_then_the_plan_card(live, tmp_path):
    """Plan mode [live, plan_e2e.jsonl]: the CLI writes ~/.claude/plans/<name>.md, then ExitPlanMode
    {plan, planFilePath} reaches the prompt tool; GDW shows its plan card and leaves Plan mode on approval."""
    sid = live.session(_project(tmp_path), mode="plan")
    live.send(sid, "exitplan")
    card = _answer(live, sid, "approve")
    assert card["kind"] == "claude_code_plan" and card["payload"]["markdown"] == "Create hello.txt containing hi.\n"
    live.wait_idle(sid)
    hooks = {e["tool"]: e["response"]["response"] for e in live.events("hook")}
    assert hooks["Write"] == {} and hooks["ExitPlanMode"] == {}  # the plan file: no say in Plan mode
    assert live.events("plan_file")[-1] == {"event": "plan_file", "allowed": True, "how": "rules"}
    assert live.events("decision")[-1]["decision"]["behavior"] == "allow"
    assert live.get(sid)["mode"] == "ask"
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Plan: allow (prompt_tool)"
    # Keep planning: the deny goes back to Claude Code with the feedback.
    live.c.patch(f"/api/sessions/{sid}", json={"mode": "plan"})
    live.send(sid, "exitplan again")
    (card,) = live.wait_for(lambda: live.pending(sid))
    live.c.post(f"/api/approvals/{card['id']}", json={"decision": "deny", "note": "shorter"})
    live.wait_idle(sid)
    d = live.events("decision")[-1]["decision"]
    assert d["behavior"] == "deny" and "shorter" in d["message"] and live.get(sid)["mode"] == "plan"


def test_ask_user_question_card_and_answer(live, tmp_path):
    sid = live.session(_project(tmp_path), mode="plan")
    live.send(sid, "askq")
    (card,) = live.wait_for(lambda: live.pending(sid))
    assert card["kind"] == "claude_code_question" and [b["label"] for b in card["payload"]["buttons"]][:2] == ["Red", "Blue"]
    live.c.post(f"/api/approvals/{card['id']}", json={"decision": "approve", "choice": "o1"})
    live.wait_idle(sid)
    d = live.events("decision")[-1]["decision"]
    assert d["behavior"] == "allow" and d["updatedInput"]["answers"] == {"Which color?": "Blue"}
    assert live.events("answers")[-1]["answers"] == {"Which color?": "Blue"}


def test_ask_user_question_picks_other_and_multi_select(tmp_path):
    """The question card answers like Claude's: options are picked then submitted, Other text replaces a
    single pick or joins several, and only the card's own option ids are accepted."""
    import asyncio

    S = AppState(db_path=tmp_path / "q.db")
    cc = ccm.ClaudeCode(S)
    sid = S.store.create(folder=str(_project(tmp_path)), mode="ask")["id"]
    q = {"question": "Which?", "header": "Pick", "options": [{"label": "Red", "description": "warm"}, {"label": "Blue"}]}

    async def ask(question, **answer):
        task = asyncio.create_task(cc._ask_question(sid, {"questions": [question]}))
        for _ in range(200):
            if pending := S.approvals.pending(sid):
                break
            await asyncio.sleep(0.01)
        card = pending[0]
        assert card["payload"]["question"]["options"][0] == {"id": "o0", "label": "Red", "description": "warm"}
        S.approvals.resolve(card["id"], "approve", choice="submit", **answer)
        return (await task)["updatedInput"]["answers"]["Which?"]

    async def go():
        assert await ask(q, choices=["o1"]) == "Blue"
        assert await ask(q, choices=["o0"], note="Green") == "Green"
        assert await ask(q, note="  Green  ") == "Green"
        multi = {**q, "multiSelect": True}
        assert await ask(multi, choices=["o0", "o1"]) == "Red, Blue"
        assert await ask(multi, choices=["o1"], note="Green") == "Blue, Green"

        task = asyncio.create_task(cc._ask_question(sid, {"questions": [q]}))
        while not (pending := S.approvals.pending(sid)):
            await asyncio.sleep(0.01)
        with pytest.raises(ValueError):
            S.approvals.resolve(pending[0]["id"], "approve", choice="submit", choices=["o9"])
        S.approvals.resolve(pending[0]["id"], "deny", choice="skip")
        assert (await task)["behavior"] == "deny"

    asyncio.run(go())


def test_approve_tool_accepts_other_input_shapes(tmp_path):
    import asyncio

    S = AppState(db_path=tmp_path / "u.db")
    cc = ccm.ClaudeCode(S)
    folder = _project(tmp_path)
    sid = S.store.create(folder=str(folder), mode="plan")["id"]

    async def go():
        a = await cc.approve(sid, {"toolName": "Bash", "toolInput": {"command": "ls"}})
        b = await cc.approve(sid, {"request": {"tool_name": "Edit", "tool_input": {"file_path": "x", "old_string": "a"}}})
        c = await cc.approve(sid, {})
        d = await cc.approve(sid, {"tool_name": "mcp__gdw__task_boards", "input": {}})
        e = await cc.pre_tool_use(sid, {"tool_name": "mcp__gdw__approve", "tool_input": {}})
        f = await cc.pre_tool_use(sid, {"tool_name": "ExitPlanMode", "tool_input": {"plan": "p"}})
        g = await cc.pre_tool_use(sid, {"tool_name": "Read", "tool_input": {"file_path": "/etc/passwd"}})
        plan = str(ccm.plans_dir() / "my-plan.md")
        h = await cc.pre_tool_use(sid, {"tool_name": "Write", "tool_input": {"file_path": plan, "content": "the plan"}})
        i = await cc.decide(sid, "Write", {"file_path": plan, "content": "the plan"})
        j = await cc.pre_tool_use(sid, {"tool_name": "Write", "tool_input": {
            "file_path": str(ccm.plans_dir() / ".." / "settings.md"), "content": "x"}})
        k = await cc.pre_tool_use(sid, {"tool_name": "Write", "tool_input": {
            "file_path": str(ccm.plans_dir() / "sub" / "x.md"), "content": "x"}})
        S.store.update(sid, mode="ask")
        m = await cc.pre_tool_use(sid, {"tool_name": "Write", "tool_input": {"file_path": plan}})  # outside Plan mode
        return a, b, c, d, e, f, g, h, i, j, k, m

    a, b, c, d, e, f, g, h, i, j, k, m = asyncio.run(go())
    assert a == {"behavior": "deny", "message": "Plan only mode: no commands."}
    assert b == {"behavior": "deny", "message": "Plan only mode: no edits."}
    assert c["behavior"] == "deny" and "Malformed" in c["message"]
    assert d == {"behavior": "allow", "updatedInput": {}}
    assert e["hookSpecificOutput"]["permissionDecision"] == "deny"  # the model can't call the prompt tool
    assert f == {}  # left to the CLI's plan flow and then the prompt tool (GDW's plan card)
    assert g["hookSpecificOutput"]["permissionDecision"] == "deny"  # outside the session folder
    assert h == {}  # Plan mode's plan file: the CLI's own plan rules
    assert i == {"behavior": "allow", "updatedInput": {"file_path": str(ccm.plans_dir() / "my-plan.md"), "content": "the plan"}}
    assert cc._plans[sid] == "the plan"
    for refused in (j, k):  # not directly inside the plans folder
        assert refused["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert m["hookSpecificOutput"] == {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": f"{ccm.plans_dir() / 'my-plan.md'} is outside the session folder."}


def test_plan_mode_is_respected(live, tmp_path):
    folder = _project(tmp_path)
    sid = live.session(folder, mode="plan")
    live.send(sid, "hook")
    live.wait_idle(sid)
    resp = live.events("hook")[-1]["response"]
    assert resp["subtype"] == "success"
    out = resp["response"]["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and out["permissionDecisionReason"] == "Plan only mode: no edits."
    assert _opt(live.starts()[-1]["argv"], "--permission-mode") == "plan"
    assert not live.pending(sid) and not (folder / "plan.txt").exists()
    # A command in Plan: refused by the hook without a card.
    live.send(sid, "prompt")
    live.wait_idle(sid)
    out = live.events("hook")[-1]["response"]["response"]["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and out["permissionDecisionReason"] == "Plan only mode: no commands."
    assert not live.pending(sid)
    # Switching to Accept edits restarts the process (resumed) in acceptEdits; the hook then allows the Write.
    live.c.patch(f"/api/sessions/{sid}", json={"mode": "accept_edits"})
    live.send(sid, "hook")
    live.wait_idle(sid)
    last = live.starts()[-1]["argv"]
    assert _opt(last, "--permission-mode") == "acceptEdits" and _opt(last, "--resume")
    assert live.events("hook")[-1]["response"]["response"]["hookSpecificOutput"]["permissionDecision"] == "allow"


# ---------------------------------------------------------------- login


def test_not_logged_in_shows_the_login_card(live, tmp_path, monkeypatch):
    cfg_file = tmp_path / "home-dir" / "fake_claude.json"
    cfg = json.loads(cfg_file.read_text())
    cfg_file.write_text(json.dumps({**cfg, "auth": {"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}}))
    live.S.extensions["claude_code"].probe.forget()
    st = live.c.get("/api/claude-code/status", params={"refresh": 1}).json()
    assert st["installed"] and not st["logged_in"] and st["version"] == "2.1.308 (Claude Code)"
    assert st["auth"]["authMethod"] == "none"
    sid = live.session(_project(tmp_path))
    live.send(sid, "hello")
    live.wait_idle(sid)
    last = live.msgs(sid)[-1]
    assert last["meta"]["error_kind"] == "claude_login" and last["content"][0]["text"] == LOGIN_HINT
    assert "claude auth login" in LOGIN_HINT and not live.starts()  # nothing was started
    # Logged in now: Retry answers the message.
    cfg_file.write_text(json.dumps(cfg))
    assert live.c.post(f"/api/claude-code/sessions/{sid}/retry").json()["started"]
    live.wait_idle(sid)
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Hello from fake claude (turn 1)."


def test_login_error_during_a_turn_shows_the_card(live, tmp_path):
    sid = live.session(_project(tmp_path))
    live.send(sid, "nologin")
    live.wait_idle(sid)
    assert live.msgs(sid)[-1]["meta"]["error_kind"] == "claude_login"


def test_harness_choice_needs_the_cli(live, tmp_path):
    live.S.config.claude_code["cli_path"] = str(tmp_path / "missing" / "claude")
    live.S.extensions["claude_code"].probe.forget()
    r = live.c.post("/api/sessions", json={"harness": "claude_code"})
    assert r.status_code == 400 and "claude" in r.json()["detail"]
    assert live.c.post("/api/sessions", json={"harness": "nope"}).status_code == 400
    env = live.c.get("/api/environment").json()
    assert env["harnesses"]["claude_code"] is False and env["claude_code"]["installed"] is False


def test_settings_section(live):
    r = live.c.patch("/api/settings", json={"claude_code": {"setting_sources": "user,project", "load_user_mcp": True}})
    assert r.status_code == 200 and r.json()["claude_code"]["setting_sources"] == "user,project"
    assert live.c.patch("/api/settings", json={"claude_code": {"setting_sources": "user,evil"}}).status_code == 400
    st = live.c.get("/api/claude-code/status").json()
    assert st["settings"]["load_user_mcp"] is True and st["settings"]["setting_sources"] == "user,project"


# ------------------------------------------------ review regressions (no listening socket required)

@pytest.fixture
async def rig(tmp_path, monkeypatch):
    """Real process runner + fake CLI, isolated HOME and data dir, with no HTTP tool calls."""
    home = tmp_path / "cli-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    state = tmp_path / "state"
    state.mkdir()
    log = tmp_path / "fake.log"
    config_file = home / "fake_claude.json"
    config = {"log": str(log), "state": str(state), "fixtures": str(STREAM)}

    def configure(**changes):
        config.update(changes)
        config_file.write_text(json.dumps(config))

    configure()
    exe = tmp_path / "fake-claude"
    exe.write_text(f"#!{sys.executable}\n" + FAKE.read_text())
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    # A private copy: get_config() is cached and shared, so tests that tune app.config.claude_code would leak.
    app = AppState(config=get_config().model_copy(deep=True), db_path=tmp_path / "regressions.db")
    app.config.claude_code["cli_path"] = str(exe)
    app.listen_port = 8765  # Only written into MCP config; these tests never connect to it.
    cc = ccm.ClaudeCode(app)
    app.extensions["claude_code"] = cc
    s = app.store.create(folder=str(_project(tmp_path)), model="claude-sonnet-5-5", skills=[], effort="low")
    sid = s["id"]

    async def send(text="hello"):
        app.store.add_message(sid, Message.user(text))
        await asyncio.wait_for(cc.run_turn(app.store.get(sid)), 5)

    def entries():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    yield SimpleNamespace(app=app, cc=cc, sid=sid, configure=configure, send=send, entries=entries,
                          state=state, exe=exe, folder=Path(s["folder"]))
    await cc.aclose()


async def _eventually(predicate):
    async def wait():
        while not (result := predicate()):
            await asyncio.sleep(0.01)
        return result

    return await asyncio.wait_for(wait(), 3)


def test_env_allowlist_preserves_only_documented_names():
    keep = {k: "value" for k in ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE",
                               "TERM", "TMPDIR", "TZ", "SSH_AUTH_SOCK", "HTTP_PROXY", "https_proxy", "No_PrOxY",
                               "ALL_PROXY", "XDG_CONFIG_HOME", "__CF_USER_TEXT_ENCODING")}
    assert child_env({**keep, **LEAKY, "FAKE_CLAUDE_LOG": "not-allowed", "MCP_TOOL_TIMEOUT": "1"}) == {
        **keep, "MCP_TOOL_TIMEOUT": str(24 * 3600 * 1000)}


def test_env_allowlist_keeps_the_windows_profile_and_system_names():
    # Python on Windows reports these names in whatever case Windows stores them in; `claude` needs USERPROFILE
    # to find the login `claude auth login` saved, and Node/cmd.exe need SystemRoot, ComSpec and PATHEXT to start.
    win = {"Path": r"C:\\Windows", "USERPROFILE": r"C:\\Users\\a", "APPDATA": r"C:\\Users\\a\\AppData\\Roaming",
           "LOCALAPPDATA": r"C:\\Users\\a\\AppData\\Local", "HOMEDRIVE": "C:", "HOMEPATH": r"\\Users\\a",
           "SystemRoot": r"C:\\Windows", "ComSpec": r"C:\\Windows\\system32\\cmd.exe", "PATHEXT": ".COM;.EXE;.CMD",
           "TEMP": r"C:\\Temp", "TMP": r"C:\\Temp", "USERNAME": "a", "ProgramFiles": r"C:\\Program Files",
           "ProgramFiles(x86)": r"C:\\Program Files (x86)", "windir": r"C:\\Windows", "NUMBER_OF_PROCESSORS": "8"}
    assert child_env({**win, **LEAKY}) == {**win, "MCP_TOOL_TIMEOUT": str(24 * 3600 * 1000)}


def test_find_cli_on_windows_finds_claude_exe_and_npm_cmd(tmp_path, monkeypatch):
    from gamedevworkstation.features import claude_cli as cli
    cfg = SimpleNamespace(claude_code={})
    monkeypatch.delenv("GDW_CLAUDE_CLI_SEARCH", raising=False)
    monkeypatch.setattr(cli, "_windows", lambda: True)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)  # the GUI app's PATH often lacks ~/.local/bin
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert cli.find_cli(cfg) is None
    npm = tmp_path / "Roaming" / "npm" / "claude.cmd"
    npm.parent.mkdir(parents=True)
    npm.write_text("@echo off")
    npm.chmod(0o755)
    assert cli.find_cli(cfg) == str(npm)
    native = tmp_path / ".local" / "bin" / "claude.exe"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"MZ")
    native.chmod(0o755)
    assert cli.find_cli(cfg) == str(native)  # the native installer wins over npm


@pytest.mark.parametrize("sources", ["", "user", "project,local", "user,project,local", " user, project "])
def test_settings_isolation_flags(tmp_path, sources):
    argv = ccm.build_argv("fake", session_id="12345678-1234-1234-1234-123456789abc", resume=None,
                          model="m", effort=None, mode="ask", mcp_config=tmp_path / "m.json", add_dirs=[],
                          system_prompt=None, setting_sources=sources, strict_mcp=True)
    assert "--safe-mode" not in argv  # 2.1.308: it also drops the --mcp-config servers (init.jsonl)
    assert _opt(argv, "--setting-sources") == sources.replace(" ", "")
    assert "--strict-mcp-config" in argv and "--restricted" not in argv
    with pytest.raises(ValueError, match="setting sources"):
        ccm.build_argv("fake", session_id="12345678-1234-1234-1234-123456789abc", resume=None,
                       model="m", effort=None, mode="ask", mcp_config=tmp_path / "m.json", add_dirs=[],
                       system_prompt=None, setting_sources="user,evil", strict_mcp=False)


@pytest.mark.parametrize("init", [{"hooks": ["hook"]}, {"plugins": [{"name": "plugin"}]},
                                 {"mcp_servers": [{"name": "foreign", "status": "connected"}]},
                                 {"mcp_servers": ["foreign"]}])
@pytest.mark.parametrize("sources", ["", "user,project"])
async def test_init_customizations_fail_closed(rig, init, sources):
    rig.app.config.claude_code["setting_sources"] = sources
    rig.configure(init=init)
    await rig.send()
    await _eventually(lambda: rig.sid not in rig.cc.procs)
    errors = [m for m in rig.app.store.messages(rig.sid) if m.meta.get("error")]
    assert len(errors) == 1 and "settings isolation failed" in errors[0].text()
    assert not rig.cc.mcp._tokens
    assert not list((data_dir() / "claude_code" / rig.sid).glob("*.json"))
    assert not [m for m in rig.app.store.messages(rig.sid) if m.meta.get("harness")]


async def test_init_accepts_missing_fields_and_explicit_customization_opt_in(rig):
    rig.configure(init={"hooks": None, "plugins": None, "mcp_servers": None})
    await rig.send()
    p = rig.cc.procs[rig.sid]
    p._on_system({"subtype": "init"}, None)
    assert p.inited and not p.fatal_error
    await rig.cc.close_session(rig.sid)
    rig.app.config.claude_code.update(setting_sources="user,project", load_user_mcp=True)
    rig.configure(init={"mcp_servers": [{"name": "allowed"}]})
    await rig.send()
    assert not rig.cc.procs[rig.sid].fatal_error
    argv = [e["argv"] for e in rig.entries() if "argv" in e][-1]
    assert "--safe-mode" not in argv and "--strict-mcp-config" not in argv
    assert _opt(argv, "--setting-sources") == "user,project"


@pytest.mark.parametrize("failure", ["error", "timeout", "cancel"])
async def test_hook_initialization_failure_cleans_everything(rig, monkeypatch, failure):
    rig.configure(hook="timeout" if failure == "cancel" else failure)
    monkeypatch.setattr(ccm, "INIT_TIMEOUT_S", 0.1 if failure == "timeout" else 2)
    seen = []
    original = ccm.Proc.request

    async def capture(p, *args, **kwargs):
        seen.append(p)
        return await original(p, *args, **kwargs)

    monkeypatch.setattr(ccm.Proc, "request", capture)
    if failure == "cancel":
        task = asyncio.create_task(rig.send())
        await _eventually(lambda: seen)
        assert seen[0].starting and not seen[0].hook_ok
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await rig.send()
    (p,) = seen
    assert p.proc.returncode is not None and not p.hook_ok
    assert rig.sid not in rig.cc.procs and not p.mcp_file.exists()
    assert rig.cc.mcp.session_for(p.token) is None
    assert "hook registration failed" in rig.app.store.messages(rig.sid)[-1].text()
    assert not [e for e in rig.entries() if e.get("event") == "user"]


async def test_ensure_never_reuses_a_process_without_its_hook(rig, monkeypatch):
    await rig.send()
    old = rig.cc.procs[rig.sid]
    assert old.hook_ok and not old.starting
    old.hook_ok = False
    new = await rig.cc._ensure(rig.app.store.get(rig.sid), old.signature[1], "low", old.cc_session)
    assert new is not old and new.hook_ok and not new.starting
    assert old.proc.returncode is not None and not old.mcp_file.exists()
    assert rig.cc.mcp.session_for(new.token) == rig.sid


async def test_process_eof_revokes_token_unlinks_config_and_terminates_group(rig, monkeypatch):
    await rig.send()
    p = rig.cc.procs[rig.sid]
    actions = []
    killpg, release = os.killpg, ccm.CHILDREN.release

    def signal_group(pid, sig):
        if pid == p.proc.pid and sig == signal.SIGTERM:
            actions.append("term")
        return killpg(pid, sig)

    def release_group(pid):
        if pid == p.proc.pid:
            actions.append("release")
        return release(pid)

    monkeypatch.setattr(ccm.os, "killpg", signal_group)
    monkeypatch.setattr(ccm.CHILDREN, "release", release_group)
    await rig.send("hello exit")
    await asyncio.wait_for(p.reader, 3)
    assert actions == ["term", "release"]
    assert rig.sid not in rig.cc.procs and not p.mcp_file.exists()
    assert rig.cc.mcp.session_for(p.token) is None


@pytest.mark.parametrize("error", [ProcessLookupError, PermissionError])
async def test_eof_ignores_expected_process_group_signal_errors(rig, monkeypatch, error):
    await rig.send()
    p = rig.cc.procs[rig.sid]
    original = os.killpg

    def killpg(pid, sig):
        if pid == p.proc.pid and sig == signal.SIGTERM:
            raise error()
        return original(pid, sig)

    monkeypatch.setattr(ccm.os, "killpg", killpg)
    await rig.send("hello exit")
    await asyncio.wait_for(p.reader, 3)
    assert rig.sid not in rig.cc.procs and not p.mcp_file.exists()
    assert rig.cc.mcp.session_for(p.token) is None


async def test_old_process_cleanup_preserves_replacement_registration_and_token(rig):
    await rig.send()
    old = rig.cc.procs[rig.sid]
    token = rig.cc.mcp.issue(rig.sid)
    replacement = object()
    rig.cc.procs[rig.sid] = replacement
    try:
        await old.kill()
        assert rig.cc.procs[rig.sid] is replacement
        assert rig.cc.mcp.session_for(token) == rig.sid
        assert not old.mcp_file.exists()
    finally:
        rig.cc.procs.pop(rig.sid, None)
        rig.cc.mcp.revoke(rig.sid)


@pytest.mark.parametrize("failure", ["path", "write", "config", "prompt", "E2BIG"])
async def test_spawn_failures_revoke_and_unlink(rig, monkeypatch, failure):
    await rig.cc.probe.status()
    if failure == "path":
        def fail():
            raise OSError("bad data dir")
        monkeypatch.setattr(ccm, "data_dir", fail)
    elif failure == "write":
        original = os.open

        def fail(path, *args, **kwargs):
            if "claude_code" in str(path):
                raise PermissionError("can't write config")
            return original(path, *args, **kwargs)
        monkeypatch.setattr(ccm.os, "open", fail)
    elif failure == "config":
        def fail(*_):
            raise ValueError("bad MCP config")
        monkeypatch.setattr(rig.cc.mcp, "config_json", fail)
    elif failure == "prompt":
        def fail(*_):
            raise ValueError("bad prompt")
        monkeypatch.setattr(rig.cc, "_system_prompt", fail)
    else:
        monkeypatch.setattr(ccm.asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError(errno.E2BIG, "too large")))
    await rig.send()
    assert not rig.cc.procs and not rig.cc.mcp._tokens
    assert not list((data_dir() / "claude_code" / rig.sid).glob("*.json"))
    error = rig.app.store.messages(rig.sid)[-1]
    assert error.meta["error"]
    if failure == "E2BIG":
        assert "command line too large (E2BIG)" in error.text()


async def test_session_purge_removes_only_its_resolved_folder(rig, tmp_path):
    from gamedevworkstation.features.sessions_mgmt import purge_session

    await rig.send()
    root = data_dir() / "claude_code"
    own = root / rig.sid
    (own / "leftover").write_text("test data")
    sibling = root / "other-session"
    sibling.mkdir()
    outside = data_dir() / "outside"
    outside.mkdir()
    (outside / "keep").write_text("keep")
    (root / "escape").symlink_to(outside, target_is_directory=True)
    await rig.cc.purge_session("../outside")
    await rig.cc.purge_session("escape")
    assert (outside / "keep").exists()
    await purge_session(rig.app, rig.sid)
    assert not own.exists() and sibling.exists() and (outside / "keep").exists()


async def test_make_room_protects_starting_and_active_turns(rig, monkeypatch):
    rig.app.config.claude_code["max_processes"] = 1
    procs = {
        "starting": SimpleNamespace(sid="starting", alive=True, starting=True, turn=None, last_used=0),
        "busy": SimpleNamespace(sid="busy", alive=True, starting=False, turn=object(), last_used=1),
        "idle": SimpleNamespace(sid="idle", alive=True, starting=False, turn=None, last_used=2),
    }
    rig.cc.procs.update(procs)
    closed = []

    async def close(sid, **_):
        closed.append(sid)
        rig.cc.procs.pop(sid)

    monkeypatch.setattr(rig.cc, "close_session", close)
    await rig.cc._make_room("new")
    assert closed == ["idle"] and set(rig.cc.procs) == {"starting", "busy"}
    rig.cc.procs.clear()


async def test_make_room_during_hook_startup_keeps_process(rig, monkeypatch):
    rig.app.config.claude_code["max_processes"] = 1
    entered, finish = asyncio.Event(), asyncio.Event()
    request = ccm.Proc.request

    async def pause(p, *args, **kwargs):
        entered.set()
        await finish.wait()
        return await request(p, *args, **kwargs)

    monkeypatch.setattr(ccm.Proc, "request", pause)
    task = asyncio.create_task(rig.send())
    await asyncio.wait_for(entered.wait(), 3)
    p = rig.cc.procs[rig.sid]
    assert p.starting
    await rig.cc._make_room("another-session")
    assert rig.cc.procs[rig.sid] is p and p.alive
    finish.set()
    await task
    assert not p.starting and p.hook_ok


@pytest.mark.parametrize("error", ["unknown option --something", "Not logged in", "temporary network error"])
@pytest.mark.parametrize("hook_enabled", [True, False])
async def test_pre_init_exit_preserves_resume_and_totals(rig, error, hook_enabled):
    rig.app.config.claude_code["pre_tool_hook"] = hook_enabled
    await rig.send()
    settings = rig.app.store.get(rig.sid)["settings"]
    await rig.cc.close_session(rig.sid)
    rig.configure(startup_error=error)
    await rig.send()
    saved = rig.app.store.get(rig.sid)["settings"]
    assert saved["claude_code_session"] == settings["claude_code_session"]
    assert saved["claude_code_totals"] == settings["claude_code_totals"]
    starts = [e for e in rig.entries() if "argv" in e]
    assert len(starts) == 2 and _opt(starts[-1]["argv"], "--resume") == settings["claude_code_session"]
    assert rig.app.store.messages(rig.sid)[-1].meta.get("error")


async def test_only_matching_resume_error_starts_fresh(rig):
    await rig.send()
    old = rig.app.store.get(rig.sid)["settings"]["claude_code_session"]
    await rig.cc.close_session(rig.sid)
    (rig.state / f"{old}.json").unlink()
    await rig.send()
    new = rig.app.store.get(rig.sid)["settings"]["claude_code_session"]
    assert old != new
    assert len([e for e in rig.entries() if "argv" in e]) == 3
    assert rig.app.store.messages(rig.sid)[-1].text() == "Hello from fake claude (turn 1)."
    # The failed resume's own result (num_turns 0) records nothing.
    assert [r["cost_usd"] for r in rig.app.db.all("SELECT cost_usd FROM usage_records WHERE session_id=?", [rig.sid])] == [
        pytest.approx(0.01), pytest.approx(0.01)]


async def test_system_prompt_has_utf8_byte_cap_and_truncation_note(rig):
    rig.app.prompt_notes.append(lambda _: "Context: " + "😀" * 70000)
    (rig.folder / "CLAUDE.md").write_text("Project instructions " * 10000)
    prompt = rig.cc._system_prompt(rig.app.store.get(rig.sid), rig.folder)
    assert len(prompt.encode("utf-8")) <= 64 * 1024
    assert prompt.startswith(ccm.CONTEXT_HEAD) and prompt.endswith(ccm.PROMPT_TRUNCATED)
    await rig.send()
    argv = next(e["argv"] for e in rig.entries() if "argv" in e)
    assert len(_opt(argv, "--append-system-prompt").encode("utf-8")) <= 64 * 1024
    assert not any("append-system-prompt-file" in a for a in argv)


def test_system_prompt_names_mcp_skill_tools_not_builtin_mapping(rig):
    """Claude Code sessions get the real skill tool names (deferred MCP tools behind ToolSearch), and not
    the built-in harness's Bash → run_command mapping."""
    from gamedevworkstation.skills import TOOL_MAPPING_NOTE
    s = rig.app.store.get(rig.sid)
    s["settings"] = {**s["settings"], "skill_mode": "progressive"}
    prompt = rig.cc._system_prompt(s, rig.folder)
    assert "<skill-index>" in prompt and ccm.CC_SKILL_NOTE in prompt
    assert "select:mcp__gdw__read_skill,mcp__gdw__unload_skill" in prompt
    assert TOOL_MAPPING_NOTE not in prompt
    s["settings"] = {k: v for k, v in s["settings"].items() if k != "skill_mode"}
    assert ccm.CC_SKILL_NOTE not in rig.cc._system_prompt(s, rig.folder)


@pytest.mark.parametrize("location", ["stderr", "result"])
async def test_cli_diagnostics_redact_all_secret_shapes(rig, location):
    secret = "sk-test_1234567890-secret"
    text = f"Not logged in: $TOKEN Bearer arbitrary-secret {secret}"
    if location == "result":
        rig.configure(result_error=text)
    else:
        rig.configure(stderr=text)
    await rig.send()
    p = rig.cc.procs[rig.sid]
    if location == "stderr":
        await _eventually(lambda: p.stderr)
        assert p.token not in p.stderr and secret not in p.stderr and "arbitrary-secret" not in p.stderr
        rig.cc._error(rig.sid, p.stderr)
    stored = json.dumps([m.model_dump(mode="json") for m in rig.app.store.messages(rig.sid)])
    assert p.token not in stored and secret not in stored and "arbitrary-secret" not in stored
    assert "[REDACTED]" in stored


async def test_malformed_cli_events_cannot_leak_secrets_in_error_logs(rig, caplog):
    await rig.send()
    p = rig.cc.procs[rig.sid]
    # A malformed numeric total raises inside event handling; its exception must also be scrubbed.
    p.proc.stdout.feed_data((json.dumps({"type": "result", "total_cost_usd": p.token}) + "\n").encode())
    await _eventually(lambda: [r for r in caplog.records if "event result failed" in r.message])
    assert p.token not in caplog.text and "[REDACTED]" in caplog.text


async def test_api_login_usage_and_spend_limit_path(rig):
    from gamedevworkstation.usage import BudgetExceeded

    rig.configure(auth={"loggedIn": True, "authMethod": "api_key"})
    rig.app.config.limits.update(global_daily_usd=0.005, session_usd=0.005)
    await rig.send()
    row = rig.app.db.one("SELECT * FROM usage_records WHERE session_id=?", [rig.sid])
    assert row["billing"] == "api" and row["cost_usd"] == pytest.approx(0.01)
    reply = [m for m in rig.app.store.messages(rig.sid) if m.meta.get("harness")][-1]
    assert reply.meta["billing"] == "api"
    assert rig.app.usage.spent_session(rig.sid) == pytest.approx(0.01)
    with pytest.raises(BudgetExceeded):
        await rig.send()
    assert len([e for e in rig.entries() if e.get("event") == "user"]) == 1


async def test_api_login_already_over_limit_never_spawns(rig):
    from gamedevworkstation.usage import BudgetExceeded

    rig.configure(auth={"loggedIn": True, "authMethod": "api_key"})
    rig.app.config.limits["session_usd"] = 0.005
    rig.app.usage.record(provider="anthropic", model="m", session_id=rig.sid, usage=Usage(cost_usd=0.01))
    with pytest.raises(BudgetExceeded):
        await rig.send()
    assert not rig.cc.procs and not [e for e in rig.entries() if "argv" in e]


async def test_subscription_rows_excluded_from_campaigns_and_context(rig):
    from gamedevworkstation.features.campaigns import Campaigns
    from gamedevworkstation.features.session_routes import context_breakdown

    app, sid = rig.app, rig.sid
    mgr = Campaigns(app)
    app.db.insert("campaign_sessions", {"campaign_id": "test-campaign", "session_id": sid, "started_at": 0})
    baseline = context_breakdown(app, sid)
    tokens = max(baseline["total"], 10)
    app.usage.record(provider="anthropic", model=app.store.get(sid)["model"], session_id=sid,
                     usage=Usage(input_tokens=tokens, cost_usd=0.1), billing="api")
    before = context_breakdown(app, sid)
    app.usage.record(provider="anthropic", model=app.store.get(sid)["model"], session_id=sid,
                     usage=Usage(input_tokens=int(tokens * 1.5), cost_usd=99), billing="subscription")
    assert mgr.spend("test-campaign") == pytest.approx(0.1)
    assert mgr._last_request_tokens(sid) == tokens
    assert context_breakdown(app, sid) == before


async def test_subscription_rows_do_not_consume_subagent_job_budget(rig, monkeypatch):
    from gamedevworkstation.agent.tools import ToolContext
    from gamedevworkstation.features.subagents import SubagentManager

    app = rig.app
    app.config.limits.update(global_daily_usd=0, session_usd=0)
    app.config.delegation["job_budget_usd"] = 0.5
    mgr = SubagentManager(app)
    monkeypatch.setattr(mgr, "_run", AsyncMock())  # Test budget gate without a provider call.
    ctx = ToolContext(app=app, session=app.store.get(rig.sid), run_id=f"main:{rig.sid}")
    app.usage.record(provider="anthropic", model="m", session_id=rig.sid, usage=Usage(cost_usd=10), billing="subscription")
    sub = await mgr.spawn(ctx, {"tier": "claude.fast", "effort": "low", "instructions": "read only"})
    await sub.task
    app.usage.record(provider="anthropic", model="m", session_id=rig.sid, usage=Usage(cost_usd=0.6), billing="api")
    with pytest.raises(ValueError, match="job_budget_usd"):
        await mgr.spawn(ctx, {"tier": "claude.fast", "effort": "low", "instructions": "read only"})


@pytest.mark.parametrize("bad", ["abc", "$(echo unsafe)", "a" * 35, "g" * 36, 123, ["not-a-uuid"]])
async def test_invalid_cli_session_ids_are_dropped_from_events_and_info(rig, bad):
    await rig.send()
    p = rig.cc.procs[rig.sid]
    good = p.cc_session
    p._on_system({"subtype": "init", "session_id": bad}, None)
    rig.cc.record_usage(rig.sid, {"session_id": bad, "total_cost_usd": 0.02}, None)
    assert rig.app.store.get(rig.sid)["settings"]["claude_code_session"] == good
    # Legacy corrupt rows also cannot produce terminal commands.
    rig.app.db.update("sessions", "id", rig.sid, {"settings": json.dumps({"claude_code_session": bad})})
    assert rig.cc.info(rig.sid)["resume_command"] is None


async def test_session_patch_rejects_invalid_uuid_and_store_drops_it(rig):
    app = create_app("t", rig.app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=H) as client:
        r = await client.patch(f"/api/sessions/{rig.sid}", json={"settings": {"claude_code_session": "abc; echo x"}})
        assert r.status_code == 400
        good = "12345678-1234-1234-1234-123456789ABC"
        r = await client.patch(f"/api/sessions/{rig.sid}", json={"settings": {"claude_code_session": good}})
        assert r.status_code == 200 and r.json()["settings"]["claude_code_session"] == good
        info = await client.get(f"/api/claude-code/sessions/{rig.sid}")
        assert info.json()["resume_command"] == f"cd {shlex.quote(str(ccm.session_cwd(rig.app.store.get(rig.sid))))} && claude --resume {good}"
    rig.app.store.update(rig.sid, settings={"claude_code_session": "invalid"})
    assert rig.app.store.get(rig.sid)["settings"]["claude_code_session"] == good
    created = rig.app.store.create(claude_code_session="invalid")
    assert "claude_code_session" not in created["settings"]


async def test_usage_per_turn_tokens_with_increasing_cumulative_cost(rig):
    session_id = "12345678-1234-1234-1234-123456789abc"
    for cost in (0.01, 0.02):
        rig.cc.record_usage(rig.sid, {"session_id": session_id, "total_cost_usd": cost,
                                     "usage": {"input_tokens": 1000, "output_tokens": 800}}, None)

    rows = rig.app.db.all("SELECT * FROM usage_records WHERE session_id=? ORDER BY id", [rig.sid])
    assert len(rows) == 2
    for row in rows:
        assert (row["input_tokens"], row["output_tokens"]) == (1000, 800)
        assert row["cost_usd"] == pytest.approx(0.01)


async def test_usage_totals_track_the_conversation_across_resume(rig):
    """[live, prompt_tool.jsonl] total_cost_usd keeps counting across --resume; result.usage is per turn."""
    await rig.send()
    await rig.send()
    old = rig.cc.procs[rig.sid]
    saved = rig.app.store.get(rig.sid)["settings"]
    assert saved["claude_code_totals"] == {"cost": pytest.approx(0.02), "session_id": old.cc_session}
    await rig.cc.close_session(rig.sid)
    await rig.send()
    new = rig.cc.procs[rig.sid]
    assert new.proc.pid != old.proc.pid and new.resumed
    assert rig.app.store.get(rig.sid)["settings"]["claude_code_totals"]["cost"] == pytest.approx(0.03)
    rows = rig.app.db.all("SELECT * FROM usage_records WHERE session_id=? ORDER BY id", [rig.sid])
    assert len(rows) == 3
    for row in rows:
        assert row["cost_usd"] == pytest.approx(0.01)
        assert (row["input_tokens"], row["output_tokens"]) == (1000, 800)
    # A different conversation contributes its first total in full, even if larger than the old one.
    fresh = "12345678-1234-1234-1234-123456789abc"
    rig.cc.record_usage(rig.sid, {"session_id": fresh, "total_cost_usd": 0.1,
                                 "usage": {"input_tokens": 10000, "output_tokens": 8000}}, None)
    assert rig.app.db.all("SELECT cost_usd FROM usage_records WHERE session_id=? ORDER BY id", [rig.sid])[-1]["cost_usd"] == pytest.approx(0.1)
    # A total that went down (a rebuilt conversation) counts in full rather than negative.
    rig.cc.record_usage(rig.sid, {"session_id": fresh, "total_cost_usd": 0.04, "usage": {}}, None)
    assert rig.app.db.all("SELECT cost_usd FROM usage_records WHERE session_id=? ORDER BY id", [rig.sid])[-1]["cost_usd"] == pytest.approx(0.04)


def _stream(name: str) -> list[dict]:
    return [json.loads(x) for x in (STREAM / name).read_text().splitlines() if x.strip()]


def test_fixtures_are_redacted():
    blob = "\n".join((STREAM / f).read_text() for f in os.listdir(STREAM))
    import re

    assert not re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}", blob)  # no email address
    assert not re.search(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{8,}", blob)
    assert not re.search(r'"(orgId|orgName|email|organization)": "(?!REDACTED)', blob)
    assert not re.search(r"Bearer (?!REDACTED)[A-Za-z0-9_-]{16,}", blob)


async def test_real_stream_replays_into_gdw_messages(rig):
    """Golden replay: the real tools.jsonl and plan_e2e.jsonl stdout lines through the event mapper."""
    await rig.send()
    p = rig.cc.procs[rig.sid]
    for name in ("tools.jsonl", "plan_e2e.jsonl"):
        old = {m.id for m in rig.app.store.messages(rig.sid)}
        p.turn = ccm.Turn(sid=rig.sid, model="claude-haiku-5-5", effort="low", jid=None, gate=None)
        evs = [r["ev"] for r in _stream(name) if r["dir"] == "out" and r["ev"].get("type") != "control_request"]
        for ev in evs:
            p._on_event(ev)
        assert p.turn is None and not p.fatal_error  # the result ended the turn; init accepted (built-in plugins)
        msgs = [m for m in rig.app.store.messages(rig.sid) if m.id not in old]
        assistant = [m for m in msgs if m.role == "assistant"]
        # One GDW message per API message (several assistant events share an id), empty thinking dropped.
        ids = {e["message"]["id"] for e in evs if e.get("type") == "assistant"}
        assert len(assistant) == len(ids)
        uses = [b for e in evs if e.get("type") == "assistant" for b in e["message"]["content"] if b["type"] == "tool_use"]
        stored_uses = [b for m in assistant for b in m.content if b.type == "tool_use"]
        assert [b.id for b in stored_uses] == [b["id"] for b in uses]
        results = [b for m in msgs if m.meta.get("tool_results") for b in m.content]
        assert {r.tool_use_id for r in results} == {b["id"] for b in uses}
        assert assistant[-1].text() == next(e for e in evs if e.get("type") == "result")["result"]
        assert not any(b.type == "thinking" and not b.thinking for m in assistant for b in m.content)


async def test_safe_mode_init_fails_closed(rig):
    """[live, init.jsonl] --safe-mode drops the gdw server and still lists the user's plugins: never accepted."""
    safe = [r["ev"] for r in _stream("init.jsonl") if r["dir"] == "out"][1]
    assert safe["mcp_servers"] == [] and any(pl["path"] != "builtin" for pl in safe["plugins"])
    await rig.send()
    p = rig.cc.procs[rig.sid]
    p._on_system(safe, None)
    assert p.fatal_error and "settings isolation failed" in p.fatal_error
    assert ccm.user_plugins([{"name": "x", "path": "builtin", "source": "x@builtin"}]) == []


async def test_rate_limit_event_shows_only_when_not_allowed(rig):
    await rig.send()
    p = rig.cc.procs[rig.sid]
    real = next(r["ev"] for r in _stream("hello.jsonl") if r["dir"] == "out" and r["ev"]["type"] == "rate_limit_event")
    before = rig.app.db.one("SELECT COUNT(*) AS n FROM events WHERE session_id=? AND type='agent.status'", [rig.sid])["n"]
    p._on_event(real)  # "allowed": nothing to show
    assert rig.app.db.one("SELECT COUNT(*) AS n FROM events WHERE session_id=? AND type='agent.status'", [rig.sid])["n"] == before
    p._on_event({**real, "rate_limit_info": {**real["rate_limit_info"], "status": "rejected"}})
    row = rig.app.db.one("SELECT data FROM events WHERE session_id=? AND type='agent.status' ORDER BY rowid DESC LIMIT 1", [rig.sid])
    data = json.loads(row["data"])
    assert data["kind"] == "rate_limit" and data["text"].startswith("Claude plan limit reached (five hour)")


async def test_hooks_not_applied_fails_closed(rig):
    rig.configure(hooks_applied=False)
    await rig.send()
    assert rig.sid not in rig.cc.procs
    assert "hook registration failed" in rig.app.store.messages(rig.sid)[-1].text()
    assert not [e for e in rig.entries() if e.get("event") == "user"]


@pytest.mark.parametrize("hooks_applied", [True, False, None])
async def test_auto_mode_requires_the_gdw_hook(rig, hooks_applied):
    rig.app.store.update(rig.sid, mode="auto")
    rig.app.config.claude_code["pre_tool_hook"] = False
    rig.configure(hooks_applied=hooks_applied)
    await rig.send()
    init, = [e["request"] for e in rig.entries() if e.get("subtype") == "initialize"]
    assert init["hooks"]["PreToolUse"][0]["hookCallbackIds"] == [ccm.HOOK_ID]
    if hooks_applied is True:
        p = rig.cc.procs[rig.sid]
        assert p.hook_ok and _user_texts(rig.entries()) == ["hello"]
        p.hook_ok = False  # simulate a matching process with no confirmed registration
        rig.configure(hooks_applied=False)
        await rig.send("again")
    assert rig.sid not in rig.cc.procs
    assert "hook registration failed" in rig.app.store.messages(rig.sid)[-1].text()
    assert _user_texts(rig.entries()) == (["hello"] if hooks_applied is True else [])


async def test_denied_auto_edit_is_not_reported_as_changed(rig, monkeypatch):
    create_app("t", rig.app)  # install the real change notification and indexing path
    rig.app.store.update(rig.sid, mode="auto")
    await rig.send()
    proc = rig.cc.procs[rig.sid]
    denied = rig.folder / "denied.md"
    written = rig.folder / "written.md"
    denied.write_text("original", encoding="utf-8")
    approvals = AsyncMock()
    monkeypatch.setattr(rig.app.approvals, "ask", approvals)

    async def send(event):
        if event["type"] == "control_response":
            assert event["response"]["subtype"] == "success"
            assert event["response"]["response"] == {}
            return
        assert event["type"] == "user"
        for call_id, target in (("denied", denied), ("written", written)):
            data = {"tool_name": "Write", "tool_input": {"file_path": str(target), "content": "new"}}
            await proc._control({"type": "control_request", "request_id": call_id,
                                 "request": {"subtype": "hook_callback", "input": data, "tool_use_id": call_id}})
            if target == written:
                target.write_text("new", encoding="utf-8")
        proc._on_event({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "written", "content": "Written."},
            {"type": "tool_result", "tool_use_id": "denied", "content": "Denied.", "is_error": True},
        ]}})
        proc._on_event({"type": "result", "subtype": "success"})

    with monkeypatch.context() as patch:
        patch.setattr(proc, "send", send)
        await rig.send("write notes")
    approvals.assert_not_called()
    assert denied.read_text(encoding="utf-8") == "original"
    assert rig.app.db.one("SELECT content FROM snapshots WHERE session_id=? AND path=?",
                          [rig.sid, str(denied)]) == {"content": b"original"}
    assert [json.loads(row["data"])["path"] for row in rig.app.db.all(
        "SELECT data FROM events WHERE session_id=? AND type='file.changed'", [rig.sid])] == [str(written)]
    assert rig.app.db.all("SELECT path FROM items WHERE session_id=? AND path IS NOT NULL",
                          [rig.sid]) == [{"path": str(written)}]


async def test_model_missing_from_the_login_shows_a_notice(rig):
    rig.app.store.update(rig.sid, model="claude-nonexistent-1")
    await rig.send()
    notes = [m for m in rig.app.store.messages(rig.sid) if m.meta.get("notice") == "claude_code_model"]
    assert len(notes) == 1 and "claude-nonexistent-1" in notes[0].text()
    rig.app.store.update(rig.sid, model="claude-haiku-5-5")  # in the real initialize models list
    await rig.cc.close_session(rig.sid)
    await rig.send()
    assert len([m for m in rig.app.store.messages(rig.sid) if m.meta.get("notice") == "claude_code_model"]) == 1


@pytest.mark.parametrize("text,is_login", [("website authentication failed", False), ("authentication_failed", False),
                                         ("claude auth login", True), ("Not logged in", True),
                                         ("Invalid API key", True), ("OAuth expired", True)])
async def test_login_text_only_matches_cli_auth_diagnostics(rig, text, is_login):
    rig.configure(result_error=text)
    await rig.send()
    assert (rig.app.store.messages(rig.sid)[-1].meta.get("error_kind") == "claude_login") == is_login


async def test_unknown_non_gdw_tool_in_plan_mode_shows_approval_card(rig):
    rig.app.store.update(rig.sid, mode="plan")
    task = asyncio.create_task(rig.cc.decide(rig.sid, "UnknownTool", {"x": 1}))
    (card,) = await _eventually(lambda: rig.app.approvals.pending(rig.sid))
    assert card["kind"] == "command" and "UnknownTool" in card["payload"]["command"]
    rig.app.approvals.resolve(card["id"], "deny")
    assert (await task)["behavior"] == "deny"


def test_claude_code_docs_describe_verification_isolation_and_billing():
    root = Path(__file__).resolve().parents[1]
    for path in (root / "README.md", root / "docs" / "GUIDE.md"):
        text = " ".join(path.read_text().lower().split())
        for phrase in ("checked against claude 2.1.308", "env allowlist", "--setting-sources=",
                       "hooks, plugins and settings files are ignored", "token", "revoked",
                       "hook registration failure", "approval card", "billing='api'", "spend limits"):
            assert phrase in text, (path, phrase)
        assert "not yet verified against a live" not in text and "experimental: " not in text


async def test_tool_results_are_redacted_before_storage_and_events(rig):
    await rig.send("toolsecret")
    p = rig.cc.procs[rig.sid]
    stored = json.dumps([m.model_dump(mode="json") for m in rig.app.store.messages(rig.sid)])
    events = json.dumps([dict(r) for r in rig.app.db.all("SELECT type, data FROM events WHERE session_id=?", [rig.sid])],
                        default=str)
    assert "tool.finished" in events and "[REDACTED]" in stored
    for blob in (stored, events):
        assert p.token not in blob and "Bearer xyz" not in blob and "sk-test_1234567890-secret" not in blob


async def test_purge_expired_removes_claude_code_folder(rig):
    await rig.send()
    folder = data_dir() / "claude_code" / rig.sid
    assert folder.is_dir()
    rig.app.store.trash(rig.sid)
    rig.app.db.execute("UPDATE sessions SET deleted_at=? WHERE id=?", [time.time() - 40 * 86400, rig.sid])
    from gamedevworkstation.features.sessions_mgmt import TrashJanitor

    assert await TrashJanitor(rig.app).run_once_async() == [rig.sid]
    assert not folder.exists() and rig.sid not in rig.cc.procs


# ------------------------------------------------- chat only: the private scratch folder


def test_chat_only_session_works_in_its_scratch_folder(live, tmp_path):
    r = live.c.post("/api/sessions", json={"harness": "claude_code", "mode": "accept_edits", "model": "claude-sonnet-5-5"})
    assert r.status_code == 200, r.text
    s = r.json()
    sid = s["id"]
    assert s["folder"] is None and s["harness"] == "claude_code"
    live.send(sid, "hello")
    live.wait_idle(sid)
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Hello from fake claude (turn 1)."
    work = data_dir() / "claude_code" / sid / "work"
    (start,) = live.starts()
    assert start["cwd"] == str(work.resolve())
    assert stat.S_IMODE(work.stat().st_mode) == 0o700 and stat.S_IMODE(work.parent.stat().st_mode) == 0o700
    prompt = _opt(start["argv"], "--append-system-prompt")
    assert f"Session folder: none (chat only). Working folder: {work}" in prompt
    # The MCP config sits next to the scratch folder, outside it.
    assert Path(_opt(start["argv"], "--mcp-config")).parent == work.parent
    # Delete for good: the scratch folder goes with the session's claude_code folder.
    assert live.c.delete(f"/api/sessions/{sid}", params={"purge": True}).status_code == 200
    assert not work.parent.exists()


def test_chat_only_gate_scopes_to_the_scratch_folder(tmp_path, monkeypatch):
    from gamedevworkstation.config import sessions_dir

    monkeypatch.setattr(ccm, "plans_dir", lambda: tmp_path / "plans")
    S = AppState(db_path=tmp_path / "chat.db")
    cc = ccm.ClaudeCode(S)
    sid = S.store.create(mode="accept_edits", harness="claude_code")["id"]
    work = ccm.session_cwd(S.store.get(sid))
    assert work == data_dir() / "claude_code" / sid / "work" and work.is_dir()

    def decision(name: str, inp: dict) -> dict:
        return asyncio.run(cc.pre_tool_use(sid, {"tool_name": name, "tool_input": inp}))["hookSpecificOutput"]

    assert decision("Write", {"file_path": str(work / "notes.md"), "content": "x"})["permissionDecision"] == "allow"
    assert decision("Read", {"file_path": "notes.md"})["permissionDecision"] == "allow"  # relative: the scratch folder
    for outside in (work.parent / "mcp-x.json", sessions_dir() / sid / "x.txt", work / ".." / "escape.md", tmp_path / "x"):
        d = decision("Read", {"file_path": str(outside)})
        assert d["permissionDecision"] == "deny" and "outside the session folder" in d["permissionDecisionReason"]
    # A session with a folder keeps it.
    folder = _project(tmp_path)
    assert ccm.session_cwd({"id": sid, "folder": str(folder)}) == folder
    with pytest.raises(ValueError):
        ccm.work_dir("../escape")


@pytest.mark.parametrize("has_directory,has_transcript", [(True, False), (False, True), (True, True)])
def test_legacy_chat_only_cwd_gate_and_resume_command(tmp_path, monkeypatch, has_directory, has_transcript):
    from gamedevworkstation.config import sessions_dir

    monkeypatch.setattr(ccm, "plans_dir", lambda: tmp_path / "plans")
    app = AppState(db_path=tmp_path / "legacy.db")
    cc = ccm.ClaudeCode(app)
    transcript = "12345678-1234-1234-1234-123456789abc"
    s = app.store.create(harness="claude_code", mode="accept_edits",
                         **({"claude_code_session": transcript} if has_transcript else {}))
    legacy = sessions_dir() / s["id"]
    if has_directory:
        legacy.mkdir()
        (legacy / "notes.txt").write_text("old chat")
    assert ccm.session_cwd(s) == legacy
    assert legacy.is_dir()
    assert not (data_dir() / "claude_code" / s["id"] / "work").exists()
    allowed = asyncio.run(cc.pre_tool_use(s["id"], {
        "tool_name": "Write", "tool_input": {"file_path": str(legacy / "notes.txt"), "content": "update"},
    }))["hookSpecificOutput"]
    assert allowed["permissionDecision"] == "allow"
    denied = asyncio.run(cc.pre_tool_use(s["id"], {
        "tool_name": "Read", "tool_input": {"file_path": str(data_dir() / "claude_code" / s["id"] / "work" / "notes.txt")},
    }))["hookSpecificOutput"]
    assert denied["permissionDecision"] == "deny"
    if has_transcript:
        assert cc.info(s["id"])["resume_command"] == f"cd {shlex.quote(str(legacy))} && claude --resume {transcript}"


def test_new_chat_keeps_its_work_dir_after_saving_the_transcript(tmp_path):
    app = AppState(db_path=tmp_path / "new-chat.db")
    s = app.store.create(harness="claude_code")
    work = ccm.session_cwd(s)
    transcript = "12345678-1234-1234-1234-123456789abc"
    app.store.update(s["id"], settings={"claude_code_session": transcript})
    assert ccm.session_cwd(app.store.get(s["id"])) == work
    assert ccm.ClaudeCode(app).info(s["id"])["resume_command"] == f"cd {shlex.quote(str(work))} && claude --resume {transcript}"


@pytest.mark.parametrize("legacy", [True, False])
async def test_chat_only_cli_restarts_and_resumes_in_the_same_cwd(rig, legacy):
    from gamedevworkstation.config import sessions_dir

    rig.app.store.update(rig.sid, folder=None)
    expected = sessions_dir() / rig.sid if legacy else data_dir() / "claude_code" / rig.sid / "work"
    if legacy:
        expected.mkdir()
    await rig.send()
    transcript = rig.app.store.get(rig.sid)["settings"]["claude_code_session"]
    await rig.cc.close_session(rig.sid)
    await rig.send("again")
    starts = [e for e in rig.entries() if "argv" in e]
    assert len(starts) == 2
    assert all(e["cwd"] == str(expected) for e in starts)
    assert _opt(starts[-1]["argv"], "--resume") == transcript


def test_resume_command_shell_quotes_the_project_folder(tmp_path):
    app = AppState(db_path=tmp_path / "quoted.db")
    folder = tmp_path / "Alice's game; $(unsafe)"
    folder.mkdir()
    transcript = "12345678-1234-1234-1234-123456789abc"
    s = app.store.create(harness="claude_code", folder=str(folder), claude_code_session=transcript)
    command = ccm.ClaudeCode(app).info(s["id"])["resume_command"]
    assert command == f"cd {shlex.quote(str(folder))} && claude --resume {transcript}"
    assert shlex.split(command) == ["cd", str(folder), "&&", "claude", "--resume", transcript]


@pytest.mark.parametrize("sid", ["", ".", "..", "../escape", "a/b", "/absolute", "white space", "é", "a" * 65, "bad\n"])
def test_work_dir_rejects_invalid_session_ids(sid):
    with pytest.raises(ValueError, match="Bad session id"):
        ccm.work_dir(sid)


@pytest.mark.parametrize("sid", ["a", "A0_-", "a" * 64])
def test_work_dir_accepts_valid_session_ids(sid):
    assert ccm.work_dir(sid) == data_dir() / "claude_code" / sid / "work"


# ---------------------------------------------------------------- attachments

_PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")


def test_attachments_reach_claude_code_inline(live, tmp_path):
    """The paperclip: images, PDFs and text files go in the CLI user message as API content blocks,
    each after a label with its name; Claude Code never has to read a path outside its folder."""
    sid = live.session(_project(tmp_path))
    ups = []
    for name, data, mime in [("shot.png", _PNG, "image/png"), ("notes.txt", b"level 3 needs a door", "text/plain"),
                             ("spec.pdf", b"%PDF-1.4\n%%EOF\n", "application/pdf")]:
        r = live.c.post("/api/uploads", params={"session_id": sid}, files={"file": (name, data, mime)})
        assert r.status_code == 200, r.text
        ups.append(r.json())
    r = live.c.post(f"/api/sessions/{sid}/messages", json={"text": "hello, look at these", "attachments": ups})
    assert r.status_code == 200, r.text
    live.wait_idle(sid)
    ev = live.events("user")[-1]
    assert [b["type"] for b in ev["blocks"]] == ["text", "text", "image", "text", "document", "text", "document"]
    assert ev["blocks"][2]["media_type"] == "image/png" and ev["blocks"][2]["size"] > 0
    assert ev["blocks"][6]["media_type"] == "application/pdf"
    assert "[Attached image: shot.png]" in ev["text"] and "[Attached file: notes.txt]" in ev["text"]
    assert live.msgs(sid)[-1]["content"][0]["text"] == "Hello from fake claude (turn 1)."
    # a plain message stays a plain string
    live.send(sid, "hello again")
    live.wait_idle(sid)
    assert "blocks" not in live.events("user")[-1]


def test_attachments_over_the_turn_limit_become_a_note(tmp_path):
    from gamedevworkstation.core.types import FileBlock, Message, TextBlock

    big = tmp_path / "big.pdf"
    big.write_bytes(b"%PDF-1.4\n" + b"x" * 2000)
    small = tmp_path / "small.pdf"
    small.write_bytes(b"%PDF-1.4\n%%EOF\n")
    m = Message(role="user", content=[TextBlock(text="read these"),
                                      FileBlock(media_type="application/pdf", path=str(big), name="big.pdf"),
                                      FileBlock(media_type="application/pdf", path=str(small), name="small.pdf")])
    import gamedevworkstation.features.claude_code as ccm2

    out = ccm2._user_content([m], "Earlier in this conversation:\nhi\n\nNow: ")
    full = len(json.dumps(out))
    assert out[0]["text"].startswith("Earlier in this conversation:") and out[1]["text"] == "read these"
    orig = ccm2.MAX_TURN_MEDIA
    try:
        ccm2.MAX_TURN_MEDIA = 1000
        capped = ccm2._user_content([m], None)
    finally:
        ccm2.MAX_TURN_MEDIA = orig
    assert "left out of this request" in capped[2]["text"]  # the big (oldest) one; the newest stays
    assert capped[4]["type"] == "document" and len(json.dumps(capped)) < full


# ------------------------------------------------- Skipper mode and central-doc mode


def _docs(folder: Path, sid: str) -> Path:
    return folder / ".gdw" / "sessions" / sid


def _chat_texts(live, sid: str) -> list[str]:
    return [b.get("text", "") for m in live.msgs(sid) for b in m["content"] if b.get("type") == "text"]


def test_central_doc_is_updated_after_each_turn(live, tmp_path):
    folder = _project(tmp_path)
    sid = live.session(folder, central_doc=True)
    assert live.get(sid)["settings"]["central_doc"] is True
    live.send(sid, "hello")
    live.wait_idle(sid)
    doc = _docs(folder, sid) / "central.md"
    assert doc.read_text() == "Hello from fake claude (turn 2).\n"  # the step's reply, saved by the harness
    users = live.events("user")
    assert len(users) == 2 and users[1]["text"].startswith("GameDevWorkstation central doc update")
    assert "(empty: this is the first update)" in users[1]["text"]
    assert "Central doc mode" in _opt(live.starts()[0]["argv"], "--append-system-prompt")
    texts = _chat_texts(live, sid)
    assert "Hello from fake claude (turn 1)." in texts
    assert not any("turn 2" in t for t in texts)  # the step's reply isn't a chat message
    assert any(t.startswith("Central doc updated:") for t in texts)
    live.send(sid, "hello")
    live.wait_idle(sid)
    assert "Hello from fake claude (turn 2)." in live.events("user")[-1]["text"]  # the step sees the current doc
    assert doc.read_text() == "Hello from fake claude (turn 4).\n"
    assert len(live.starts()) == 1  # the same conversation throughout


def test_skipper_hands_off_to_a_fresh_conversation_after_each_turn(live, tmp_path):
    folder = _project(tmp_path)
    sid = live.session(folder, skipper=True)
    live.send(sid, "hello")
    live.wait_idle(sid)
    first = _opt(live.starts()[0]["argv"], "--session-id")
    handoff = _docs(folder, sid) / "handoff-001.md"
    assert handoff.read_text() == "Hello from fake claude (turn 2).\n"
    assert live.events("user")[1]["text"].startswith("GameDevWorkstation Skipper handoff")
    st = live.get(sid)["settings"]
    assert st["skipper_n"] == 1 and st["skipper_handoff"] == str(handoff)
    # The fresh conversation is started right away, from the handoff.
    live.wait_for(lambda: len(live.starts()) == 2)
    argv = live.starts()[1]["argv"]
    second = _opt(argv, "--session-id")
    assert second and second != first and _opt(argv, "--resume") is None
    sp = _opt(argv, "--append-system-prompt")
    assert "previous conversation's handoff" in sp and "Hello from fake claude (turn 2)." in sp
    assert any(t.startswith("Skipper: handoff #1 saved") for t in _chat_texts(live, sid))
    live.send(sid, "hello")
    live.wait_idle(sid)
    assert len(live.starts()) >= 2 and _opt(live.starts()[1]["argv"], "--session-id") == second  # the warm one
    new = [e["text"] for e in live.events("user")][2]
    assert new == "hello" and "Earlier in this conversation" not in new  # the handoff replaces the recap
    assert _chat_texts(live, sid).count("Hello from fake claude (turn 1).") == 2  # one per conversation
    assert (_docs(folder, sid) / "handoff-002.md").exists()
    assert live.get(sid)["settings"]["skipper_n"] == 2


def test_skipper_with_central_doc_uses_the_doc_as_the_handoff(live, tmp_path):
    folder = _project(tmp_path)
    sid = live.session(folder, skipper=True, central_doc=True)
    live.send(sid, "hello")
    live.wait_idle(sid)
    d = _docs(folder, sid)
    assert (d / "central.md").read_text() == (d / "handoff-001.md").read_text() == "Hello from fake claude (turn 2).\n"
    assert len(live.events("user")) == 2  # one step, not two


def test_modes_need_claude_code_and_quiet_steps_deny_tools(live, tmp_path):
    folder = _project(tmp_path)
    r = live.c.post("/api/sessions", json={"folder": str(folder), "harness": "builtin", "skipper": True, "central_doc": True})
    assert r.status_code == 200 and "skipper" not in r.json()["settings"] and "central_doc" not in r.json()["settings"]
    mgr = live.S.extensions["claude_code"]
    sid = live.session(folder)
    import types

    mgr.procs[sid] = types.SimpleNamespace(turn=types.SimpleNamespace(quiet=True))
    try:
        out = asyncio.run(mgr.pre_tool_use(sid, {"tool_name": "Bash", "tool_input": {"command": "ls"}}))
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert asyncio.run(mgr.decide(sid, "Write", {"file_path": "x"}))["behavior"] == "deny"
    finally:
        mgr.procs.pop(sid, None)


# ------------------------------------------------ prompt improver: the Claude Code helper transport

from gamedevworkstation.features.pi_contracts import ImproverOutcome  # noqa: E402


class FakeImprover:
    """Stands in for PromptImprover.improve_cc (owner B): optionally asks the helper, returns an outcome."""

    def __init__(self, context="", execution="", ask=None, status="proceeded", notice_on_none=True):
        self.context, self.execution, self.ask, self.status = context, execution, ask, status
        self.calls, self.replies, self.helpers, self.notice_on_none, self.app = 0, [], [], notice_on_none, None

    async def improve_cc(self, session, message, helper):
        self.calls += 1
        self.helpers.append(helper)
        status = self.status
        for prompt in ([self.ask] if isinstance(self.ask, str) else self.ask or []):
            reply = await helper(prompt)
            self.replies.append(reply)
            if reply is None:
                status = "unavailable"
                if self.notice_on_none and self.app is not None:
                    self.app.store.add_message(session["id"], Message(
                        role="assistant", content=[TextBlock(text="Prompt improver unavailable.")],
                        meta={"notice": "prompt_improver"}))
        return ImproverOutcome(status=status, context_text=self.context, execution_text=self.execution,
                               message_id=message.id)


def _install(rig_or_live, **kw) -> FakeImprover:
    app = getattr(rig_or_live, "app", None) or rig_or_live.S
    imp = FakeImprover(**kw)
    imp.app = app
    app.extensions["prompt_improver"] = imp
    return imp


def _user_texts(entries: list[dict]) -> list[str]:
    return [e["text"] for e in entries if e.get("event") == "user"]


def _helper_starts(entries: list[dict]) -> list[dict]:
    return [e for e in entries if "argv" in e and "--no-session-persistence" in e["argv"]]


def _main_starts(entries: list[dict]) -> list[dict]:
    return [e for e in entries if "argv" in e and "--no-session-persistence" not in e["argv"]]


async def test_helper_argv_denies_every_tool_and_has_no_mcp_or_shared_session(rig):
    rig.configure(pi={"text": "ok"})
    imp = _install(rig, ask="evaluate this", context="")
    await rig.send()
    helper_argv_, main_argv = _helper_starts(rig.entries())[0]["argv"], _main_starts(rig.entries())[0]["argv"]
    assert imp.replies == ["ok"] and imp.calls == 1
    assert _opt(helper_argv_, "--tools") == "" and _opt(helper_argv_, "--allowedTools") == ""
    denied = _opt(helper_argv_, "--disallowedTools").split(",")
    assert {"Bash", "Edit", "Write", "Read", "WebFetch", "Task", "AskUserQuestion"} <= set(denied)
    assert "--strict-mcp-config" in helper_argv_ and not any(a.startswith("--mcp-config") for a in helper_argv_)
    assert _opt(helper_argv_, "--setting-sources") == "" and "--permission-prompt-tool" not in " ".join(helper_argv_)
    assert _opt(helper_argv_, "--session-id") != _opt(main_argv, "--session-id")
    assert _opt(helper_argv_, "--resume") is None
    assert _opt(helper_argv_, "--model") == "claude-haiku-5-5" and _opt(helper_argv_, "--effort") == "low"
    assert "evaluate this" in _user_texts(rig.entries())[0]  # the helper got the prompt, before the real one
    assert _user_texts(rig.entries())[1] == "hello"
    assert rig.app.store.get(rig.sid)["settings"]["claude_code_session"] == _opt(main_argv, "--session-id")


async def test_helper_timeout_kills_the_process_and_the_turn_still_runs(rig, monkeypatch):
    rig.configure(pi={"mode": "hang"})
    rig.app.config.prompt_improver.update(timeout_s=1)
    pids = []
    real = ccm.HelperConv._spawn

    async def spawn(self, model):
        await real(self, model)
        pids.append(self.proc.pid)

    monkeypatch.setattr(ccm.HelperConv, "_spawn", spawn)
    imp = _install(rig, ask="slow", context="CTX")
    await rig.send()
    assert imp.replies == [None] and imp.helpers[0].failure == "timeout" and imp.helpers[0].proc is None
    assert len(pids) == 1

    async def gone():
        try:
            os.kill(pids[0], 0)
        except ProcessLookupError:
            return True
        return False

    for _ in range(100):
        if await gone():
            break
        await asyncio.sleep(0.05)
    assert await gone()
    msgs = rig.app.store.messages(rig.sid)
    assert any(m.meta.get("notice") == "prompt_improver" for m in msgs)  # the unavailable notice
    assert _user_texts(rig.entries())[-1] == "hello\n\nCTX"  # the real turn still ran
    assert msgs[-1].role == "assistant" and "Hello from fake claude" in msgs[-1].text()


async def test_helper_cancel_kills_the_process(rig, monkeypatch):
    rig.configure(pi={"mode": "hang"})
    pids = []
    real = ccm.HelperConv._spawn

    async def spawn(self, model):
        await real(self, model)
        pids.append(self.proc.pid)

    monkeypatch.setattr(ccm.HelperConv, "_spawn", spawn)
    _install(rig, ask="slow")
    rig.app.store.add_message(rig.sid, Message.user("hello"))
    task = asyncio.create_task(rig.cc.run_turn(rig.app.store.get(rig.sid)))
    await _eventually(lambda: pids)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(100):
        try:
            os.kill(pids[0], 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("helper process survived the cancel")
    assert rig.cc.procs[rig.sid].turn is None  # the main conversation is idle again
    assert not [e for e in _user_texts(rig.entries()) if e == "hello"]  # nothing was sent to it


async def test_improver_context_reaches_the_real_prompt_and_the_store_is_unchanged(rig):
    _install(rig, context="Task card: build the door.")
    await rig.send("make a door")
    assert _user_texts(rig.entries()) == ["make a door\n\nTask card: build the door."]
    stored = [m for m in rig.app.store.messages(rig.sid) if m.role == "user"]
    assert [m.text() for m in stored] == ["make a door"]
    assert rig.app.store.get(rig.sid)["settings"]["claude_code_sent"] == stored[-1].id


async def test_improver_star_execution_text_replaces_the_outbound_text(rig):
    _install(rig, execution="do it fast")
    await rig.send("*do it fast")
    assert _user_texts(rig.entries()) == ["do it fast"]
    assert [m.text() for m in rig.app.store.messages(rig.sid) if m.role == "user"] == ["*do it fast"]


def test_improver_context_keeps_attachments(live, tmp_path):
    sid = live.session(_project(tmp_path))
    imp = _install(live, context="Answered: platform = PC")
    r = live.c.post("/api/uploads", params={"session_id": sid}, files={"file": ("notes.txt", b"level 3 needs a door", "text/plain")})
    assert r.status_code == 200, r.text
    r = live.c.post(f"/api/sessions/{sid}/messages", json={"text": "hello, see notes", "attachments": [r.json()]})
    assert r.status_code == 200, r.text
    live.wait_idle(sid)
    ev = live.events("user")[-1]
    assert imp.calls == 1
    assert [b["type"] for b in ev["blocks"]] == ["text", "text", "document", "text"]
    assert "[Attached file: notes.txt]" in ev["text"] and ev["text"].endswith("Answered: platform = PC")
    assert live.get(sid)["settings"]["claude_code_sent"] == live.msgs(sid)[0]["id"]


async def test_improver_context_is_appended_on_a_resumed_session(rig):
    await rig.send("hello")  # no improver yet
    first = _opt(_main_starts(rig.entries())[0]["argv"], "--session-id")
    await rig.cc.close_session(rig.sid)  # the process died: the next turn resumes the same conversation
    imp = _install(rig, context="Resolved: 2D platformer.")
    await rig.send("add a jump")
    starts = _main_starts(rig.entries())
    assert len(starts) == 2 and _opt(starts[1]["argv"], "--resume") == first
    assert _user_texts(rig.entries())[-1] == "add a jump\n\nResolved: 2D platformer."
    assert imp.calls == 1
    await rig.send("and a double jump")  # a live process: still once per user turn, still appended
    assert imp.calls == 2 and _user_texts(rig.entries())[-1] == "and a double jump\n\nResolved: 2D platformer."


@pytest.mark.parametrize("how", ["setting_off", "cc_off", "no_improver"])
async def test_disabled_improver_leaves_the_prompt_unchanged(rig, how):
    if how == "no_improver":
        rig.app.extensions.pop("prompt_improver", None)
        imp = None
    else:
        imp = _install(rig, ask="x", context="SHOULD NOT APPEAR")
        rig.app.config.prompt_improver.update(enabled=False) if how == "setting_off" else \
            rig.app.config.prompt_improver.update(claude_code_enabled=False)
    await rig.send("hello")
    assert _user_texts(rig.entries()) == ["hello"]
    assert not _helper_starts(rig.entries())
    assert imp is None or imp.calls == 0
    assert not rig.app.db.all("SELECT * FROM usage_records WHERE feature='prompt_improver'")


async def test_improver_exception_shows_a_notice_and_the_turn_runs(rig):
    class Boom:
        async def improve_cc(self, *a):
            raise RuntimeError("boom")

    rig.app.extensions["prompt_improver"] = Boom()
    await rig.send("hello")
    assert _user_texts(rig.entries()) == ["hello"]
    assert any(m.meta.get("notice") == "prompt_improver" for m in rig.app.store.messages(rig.sid))


@pytest.mark.parametrize("effort", ["xhigh", "max"])
async def test_helper_effort_above_high_is_refused_before_spawning(rig, effort):
    rig.app.config.prompt_improver.update(effort=effort)
    imp = _install(rig, ask="anything", context="C")
    await rig.send("hello")
    assert imp.replies == [None] and imp.helpers[0].failure == "effort_refused"
    assert not _helper_starts(rig.entries())  # never spawned
    assert len(_main_starts(rig.entries())) == 1 and _user_texts(rig.entries()) == ["hello\n\nC"]


async def test_helper_usage_is_prompt_improver_subscription_and_separate_from_the_main_totals(rig):
    rig.configure(pi={"text": "ok"})
    _install(rig, ask=["one", "two"])
    await rig.send("hello")
    rows = rig.app.db.all("SELECT * FROM usage_records WHERE session_id=? ORDER BY id", [rig.sid])
    pi_rows = [r for r in rows if r["feature"] == "prompt_improver"]
    main_rows = [r for r in rows if r["feature"] != "prompt_improver"]
    assert len(pi_rows) == 2 and len(main_rows) == 1  # two helper asks, one main turn
    for r in pi_rows:
        assert r["billing"] == "subscription" and r["role"] == "assistant" and r["profile"] == "subscription"
        assert r["run_id"].startswith(f"pi:{rig.sid}:") and r["effort"] == "low"
        assert (r["input_tokens"], r["output_tokens"]) == (1000, 800) and r["cost_usd"] == pytest.approx(0.01)
    assert main_rows[0]["role"] == "main" and main_rows[0]["run_id"] == f"main:{rig.sid}"
    # subscription estimates stay outside the API spend limits, and the main conversation's totals are its own
    assert rig.app.usage.spent_session(rig.sid) == 0
    assert rig.app.store.get(rig.sid)["settings"]["claude_code_totals"]["cost"] == pytest.approx(0.01)
    hs = _helper_starts(rig.entries())
    assert len(hs) == 1  # the second ask reuses the same helper conversation


# ------------------------------------------------ prompt improver: paused, limits, Stop, exact argv

async def test_paused_outcome_sends_nothing_adds_no_notice_and_the_next_message_works(rig):
    imp = _install(rig, status="paused", context="CTX")
    await rig.send("make a door")
    assert _user_texts(rig.entries()) == []  # the real prompt never went out
    msgs = rig.app.store.messages(rig.sid)
    assert not [m for m in msgs if m.meta.get("notice") == "prompt_improver"]  # the coordinator owns that notice
    assert rig.app.store.get(rig.sid)["settings"].get("claude_code_sent") is None
    assert rig.cc.procs[rig.sid].turn is None
    imp.status = "proceeded"
    await rig.send("make a door, on PC")
    sent = _user_texts(rig.entries())  # the unsent first message rides along with the follow-up
    assert len(sent) == 1 and "make a door" in sent[0] and sent[0].endswith("make a door, on PC\n\nCTX")
    assert rig.app.store.messages(rig.sid)[-1].role == "assistant"


async def test_helper_enforces_input_output_and_budget_limits(rig):
    rig.configure(pi={"text": "ok"})
    rig.app.config.prompt_improver.update(max_input_tokens=50, budget_usd=0.005)
    imp = _install(rig, ask=["x" * 1000, "small", "again"])
    await rig.send()
    h = imp.helpers[0]
    assert imp.replies[0] is None and imp.replies[1] == "ok"  # too large: refused before a process exists
    assert imp.replies[2] is None and h.failure == "budget"  # the CLI-reported $0.01 passed the $0.005 cap
    starts = _helper_starts(rig.entries())
    assert len(starts) == 1 and _opt(starts[0]["argv"], "--max-budget-usd") == "0.0050"
    assert len([e for e in rig.entries() if e.get("event") == "user" and "small" in e["text"]]) == 1
    assert len(rig.app.db.all("SELECT * FROM usage_records WHERE feature='prompt_improver'")) == 1


async def test_helper_output_over_the_cap_is_cut_off_and_the_helper_killed(rig):
    rig.configure(pi={"text": "y" * 2000})
    rig.app.config.prompt_improver.update(max_output_tokens=20)
    imp = _install(rig, ask="go")
    await rig.send()
    assert imp.replies == [None] and imp.helpers[0].failure == "output_limit" and imp.helpers[0].proc is None


async def test_helper_checks_api_spend_only_for_api_billing(rig, monkeypatch):
    from gamedevworkstation.usage import BudgetExceeded

    checks = []

    def boom(*a, **k):
        checks.append(a)
        raise BudgetExceeded("over")

    monkeypatch.setattr(rig.app.usage, "check", boom)
    rig.configure(pi={"text": "ok"})  # subscription login
    imp = _install(rig, ask="hi")
    await rig.send()
    assert imp.replies == ["ok"] and imp.helpers[0].billing == "subscription" and not checks
    imp.helpers[0].billing = "api"
    assert await imp.helpers[0]("again") is None and imp.helpers[0].failure == "spend_limit" and checks


async def test_stop_while_the_helper_runs_kills_it_and_sends_nothing(rig, monkeypatch):
    rig.configure(pi={"mode": "hang"})
    pids = []
    real = ccm.HelperConv._spawn

    async def spawn(self, model):
        await real(self, model)
        pids.append(self.proc.pid)

    monkeypatch.setattr(ccm.HelperConv, "_spawn", spawn)
    imp = _install(rig, ask="slow", context="CTX")
    rig.app.store.add_message(rig.sid, Message.user("hello"))
    task = asyncio.create_task(rig.cc.run_turn(rig.app.store.get(rig.sid)))
    await _eventually(lambda: pids)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(100):
        try:
            os.kill(pids[0], 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError("helper process survived Stop")
    assert _user_texts(rig.entries()) == [] and rig.cc.procs[rig.sid].turn is None
    rig.configure(pi={"text": "ok"})
    await rig.send("again")  # a following message works
    assert "again" in _user_texts(rig.entries())[-1] and imp.calls == 2


def test_helper_argv_exact_shape():
    sid = "123e4567-e89b-42d3-a456-426614174000"
    argv = ccm.helper_argv("claude", session_id=sid, model="claude-haiku-5-5", effort="low", budget_usd=0.03)
    assert argv == [
        "claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
        f"--session-id={sid}", "--model=claude-haiku-5-5", f"--permission-mode={ccm.CLI_MODE['ask']}",
        "--effort=low", "--tools=", "--allowedTools=", f"--disallowedTools={','.join(ccm.HELPER_DENY)}",
        "--strict-mcp-config", "--setting-sources=", "--disable-slash-commands", "--no-session-persistence",
        f"--append-system-prompt={ccm.HELPER_SYSTEM}", "--max-budget-usd=0.0300"]
    assert "--effort=low" not in ccm.helper_argv("claude", session_id=sid, model="m", effort=None)
    with pytest.raises(ValueError):
        ccm.helper_argv("claude", session_id="nope", model="m", effort=None)


def test_helper_argv_json_schema_flag_is_compact():
    sid = "123e4567-e89b-42d3-a456-426614174000"
    argv = ccm.helper_argv("claude", session_id=sid, model="m", effort=None,
                           json_schema={"type": "object", "properties": {"a": {"type": "integer"}}})
    assert argv[-2:] == ["--json-schema", '{"type":"object","properties":{"a":{"type":"integer"}}}']
    assert "--json-schema" not in ccm.helper_argv("claude", session_id=sid, model="m", effort=None)


async def test_helper_ask_accepts_and_forwards_json_schema(tmp_path, monkeypatch):
    import inspect

    assert "json_schema" in inspect.signature(ccm.HelperConv.ask).parameters
    app = AppState(db_path=tmp_path / "h.db")
    cc = ccm.ClaudeCode(app)
    s = app.store.create(harness="claude_code")
    helper = ccm.HelperConv(cc, s, "run1")
    helper.billing = "subscription"
    seen = []

    async def dispatch(prompt, model, json_schema=None):
        seen.append(json_schema)
        return "{}"

    monkeypatch.setattr(helper, "_dispatch", dispatch)
    schema = {"type": "object"}
    assert await helper.ask("p", json_schema=schema) == "{}" and seen == [schema]
    assert await helper.ask("p") == "{}" and seen == [schema, None]


# ------------------------------------------------ PreToolUse advice (tool_hints)

def _unity_project(tmp_path: Path) -> Path:
    p = tmp_path / "unityproj"
    (p / "ProjectSettings").mkdir(parents=True)
    (p / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.3.21f1\n")
    return p


def _hook_rig(tmp_path, monkeypatch, mode="accept_edits"):
    from gamedevworkstation.features import tool_hints as th

    proj = _unity_project(tmp_path)
    sh = tmp_path / "unity.sh"
    sh.write_text("#!/bin/sh\n")
    monkeypatch.setattr(th, "_unity_sh_for", lambda _p: str(sh))
    app = AppState(db_path=tmp_path / "hint.db")
    cc = ccm.ClaudeCode(app)
    sid = app.store.create(mode=mode, harness="claude_code", folder=str(proj))["id"]
    th.reset_turn(sid)

    async def approved(*_a, **_k):  # accept_edits still asks for commands; answer instead of waiting forever
        return {"status": "approved"}

    monkeypatch.setattr(app.approvals, "ask", approved)
    return cc, sid, proj, sh


def test_pre_tool_hook_denies_raw_unity_batchmode_with_the_unity_sh_command(tmp_path, monkeypatch):
    cc, sid, proj, sh = _hook_rig(tmp_path, monkeypatch)
    cmd = "/Applications/Unity/Hub/Editor/6000.3.21f1/Unity.app/Contents/MacOS/Unity -batchmode -runTests -projectPath " + str(proj)
    out = asyncio.run(cc.pre_tool_use(sid, {"tool_name": "Bash", "tool_input": {"command": cmd}}))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and str(sh) in out["permissionDecisionReason"]


def test_pre_tool_hook_adds_a_skill_hint_as_additional_context(tmp_path, monkeypatch):
    cc, sid, proj, _ = _hook_rig(tmp_path, monkeypatch)
    out = asyncio.run(cc.pre_tool_use(sid, {"tool_name": "Edit", "tool_input": {
        "file_path": str(proj / "A.asmdef"), "old_string": "a", "new_string": "b"}}))["hookSpecificOutput"]
    assert out["permissionDecision"] == "allow" and "compile-fix-loop" in out["additionalContext"]
    again = asyncio.run(cc.pre_tool_use(sid, {"tool_name": "Edit", "tool_input": {
        "file_path": str(proj / "A.asmdef"), "old_string": "a", "new_string": "b"}}))["hookSpecificOutput"]
    assert "additionalContext" not in again  # once per skill per turn


def test_pre_tool_hook_leaves_other_commands_alone(tmp_path, monkeypatch):
    cc, sid, proj, _ = _hook_rig(tmp_path, monkeypatch)
    out = asyncio.run(cc.pre_tool_use(sid, {"tool_name": "Read", "tool_input": {"file_path": str(proj / "x.txt")}}))
    assert "additionalContext" not in out["hookSpecificOutput"] and out["hookSpecificOutput"]["permissionDecision"] == "allow"
    out = asyncio.run(cc.pre_tool_use(sid, {"tool_name": "Bash", "tool_input": {"command": "git status"}}))
    assert out.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"
    assert "additionalContext" not in out.get("hookSpecificOutput", {})


def test_pre_tool_hook_defer_path_carries_the_hint(tmp_path, monkeypatch):
    cc, sid, proj, _ = _hook_rig(tmp_path, monkeypatch)
    from gamedevworkstation.features import harnesses

    async def gate(*a, **k):
        return harnesses.DEFER

    monkeypatch.setattr(cc, "_gate", lambda _sid: gate)
    out = asyncio.run(cc.pre_tool_use(sid, {"tool_name": "Edit", "tool_input": {"file_path": str(proj / "B.asmdef")}}))
    assert out["hookSpecificOutput"].keys() == {"hookEventName", "additionalContext"}
    assert asyncio.run(cc.pre_tool_use(sid, {"tool_name": "Read", "tool_input": {"file_path": "x"}})) == {}


# ------------------------------------------------ prompt improver: routed skills (_route_skills)

def _progressive(rig, **settings):
    rig.app.store.update(rig.sid, settings={"skill_mode": "progressive", **settings})
    return rig.app.store.get(rig.sid)


def _outcome(*skills):
    return SimpleNamespace(skills=list(skills), context_text="")


def _notices(rig):
    return [m.text() for m in rig.app.store.messages(rig.sid) if m.meta.get("notice") == "skills"]


async def test_route_skills_loads_up_to_two_and_records_the_lru(rig):
    s = _progressive(rig)
    text = rig.cc._route_skills(s, _outcome("game-designer", "postmortem", "grilling"))
    assert text.count("<skill name=") == 2 and '<skill name="game-designer"' in text and '<skill name="postmortem"' in text
    assert "grilling" not in text
    assert rig.app.store.get(rig.sid)["settings"]["loaded_skills"] == ["game-designer", "postmortem"]
    note = _notices(rig)
    assert len(note) == 1 and note[0].startswith("Loaded for this request") and "game-designer, postmortem" in note[0]


async def test_route_skills_lru_evicts_the_oldest_when_full(rig):
    s = _progressive(rig, loaded_skills=["unity-router", "campaign", "replay"])
    rig.cc._route_skills(s, _outcome("game-designer"))
    assert rig.app.store.get(rig.sid)["settings"]["loaded_skills"] == ["campaign", "replay", "game-designer"]


async def test_route_skills_skips_unknown_pinned_loaded_and_not_model_invocable(rig):
    s = _progressive(rig, pinned_skills=["fan-out-claude"], loaded_skills=["postmortem"])
    text = rig.cc._route_skills(s, _outcome("no-such-skill", "claude-handoff", "fan-out-claude", "postmortem", "grilling"))
    assert text.count("<skill name=") == 1 and '<skill name="grilling"' in text
    assert rig.app.store.get(rig.sid)["settings"]["loaded_skills"] == ["postmortem", "grilling"]


@pytest.mark.parametrize("names", [[], ["no-such-skill"], ["claude-handoff"], ["fan-out-claude"], ["postmortem", "grilling"]])
async def test_route_skills_returns_empty_when_nothing_is_new(rig, names):
    s = _progressive(rig, pinned_skills=["fan-out-claude"], loaded_skills=["postmortem", "grilling"])
    assert rig.cc._route_skills(s, _outcome(*names)) == ""
    assert rig.app.store.get(rig.sid)["settings"]["loaded_skills"] == ["postmortem", "grilling"]
    assert _notices(rig) == []


async def test_route_skills_is_empty_outside_progressive_mode(rig):
    s = {**rig.app.store.get(rig.sid), "settings": {**rig.app.store.get(rig.sid)["settings"], "skill_mode": "full"}}
    rig.app.store.update(rig.sid, settings={"skill_mode": "full"})
    assert rig.cc._route_skills(s, _outcome("game-designer")) == ""
    assert not rig.app.store.get(rig.sid)["settings"].get("loaded_skills") and _notices(rig) == []
    assert rig.cc._route_skills(_progressive(rig), SimpleNamespace(context_text="")) == ""  # outcome without skills


async def test_routed_skill_text_reaches_the_outbound_prompt_before_the_card(rig):
    _progressive(rig)
    imp = _install(rig, context="Task card: build the door.")
    real = imp.improve_cc

    async def with_skills(session, message, helper):
        out = await real(session, message, helper)
        return out.model_copy(update={"skills": ["game-designer"]})

    imp.improve_cc = with_skills
    await rig.send("make a door")
    sent = _user_texts(rig.entries())[0]
    assert sent.startswith("make a door\n\n<skill name=\"game-designer\"") and sent.endswith("Task card: build the door.")
    assert sent.index("</skill>") < sent.index("Task card:")
    assert [m.text() for m in rig.app.store.messages(rig.sid) if m.role == "user"] == ["make a door"]
    assert rig.app.store.get(rig.sid)["settings"]["loaded_skills"] == ["game-designer"]


# ------------------------------------------------ tool hints + Unity steering in the PreToolUse hook

def _unity_auto(tmp_path, monkeypatch):
    folder = tmp_path / "unityproj"
    (folder / "ProjectSettings").mkdir(parents=True)
    (folder / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.3.21f1\n")
    S = AppState(db_path=tmp_path / "th.db")
    sid = S.store.create(folder=str(folder), mode="auto", harness="claude_code")["id"]
    return S, ccm.ClaudeCode(S), sid, folder


async def test_hook_denies_raw_unity_batchmode_in_auto_with_unity_sh(tmp_path, monkeypatch):
    S, cc, sid, folder = _unity_auto(tmp_path, monkeypatch)
    cmd = f"/Applications/Unity/Hub/Editor/6000.3.21f1/Unity.app/Contents/MacOS/Unity -batchmode -quit -projectPath {folder}"
    out = (await cc.pre_tool_use(sid, {"tool_name": "Bash", "tool_input": {"command": cmd}}))["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "unity.sh" in out["permissionDecisionReason"]


async def test_hook_hint_on_defer_path_has_context_and_no_decision(tmp_path, monkeypatch):
    from gamedevworkstation.features import tool_hints

    S, cc, sid, folder = _unity_auto(tmp_path, monkeypatch)
    hint = {"decision": "allow", "reason": "", "additional_context": "load skill X", "rewrite": None}
    monkeypatch.setattr(tool_hints, "pre_tool_advice", lambda *a, **k: hint)
    out = await cc.pre_tool_use(sid, {"tool_name": "Bash", "tool_input": {"command": "curl -s https://example.com"}})
    assert out == {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": "load skill X"}}
    out = await cc.pre_tool_use(sid, {"tool_name": "Bash", "tool_input": {"command": "ls"}})  # gate allows outright
    assert out["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert out["hookSpecificOutput"]["additionalContext"] == "load skill X"


async def test_hook_unchanged_when_tool_hints_raises(tmp_path, monkeypatch):
    from gamedevworkstation.features import tool_hints

    S, cc, sid, folder = _unity_auto(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise RuntimeError("hints broke")

    monkeypatch.setattr(tool_hints, "pre_tool_advice", boom)
    assert await cc.pre_tool_use(sid, {"tool_name": "Bash", "tool_input": {"command": "curl -s https://example.com"}}) == {}
    out = await cc.pre_tool_use(sid, {"tool_name": "Bash", "tool_input": {"command": "ls"}})
    assert out == {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}


def test_helper_argv_json_schema_only_when_given():
    sid = "123e4567-e89b-42d3-a456-426614174000"
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    argv = ccm.helper_argv("claude", session_id=sid, model="m", effort=None, json_schema=schema)
    assert argv[argv.index("--json-schema") + 1] == '{"type":"object","properties":{"a":{"type":"string"}}}'
    assert "--json-schema" not in ccm.helper_argv("claude", session_id=sid, model="m", effort=None)


async def test_helper_ask_json_schema_applies_to_that_call_only(rig):
    rig.configure(pi={"text": "ok"})
    schema = {"type": "object", "properties": {"v": {"type": "string"}}}

    class Imp(FakeImprover):
        async def improve_cc(self, session, message, helper):
            await helper.ask("eval", json_schema=schema)
            await helper.ask("free text")
            return ImproverOutcome(status="proceeded", context_text="", execution_text="", message_id=message.id)

    imp = Imp()
    imp.app = rig.app
    rig.app.extensions["prompt_improver"] = imp
    await rig.send()
    starts = _helper_starts(rig.entries())
    assert len(starts) == 2  # a flag is fixed per process: the free-text call gets a fresh helper without it
    assert _opt(starts[0]["argv"], "--json-schema") == json.dumps(schema, separators=(",", ":"))
    assert "--json-schema" not in starts[1]["argv"]
