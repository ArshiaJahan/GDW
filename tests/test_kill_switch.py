"""Kill switch: kill_session ends a real process tree, kill_all halts, resume re-enables."""
import asyncio
import contextlib
import os
import sys

import pytest
from gamedevworkstation.app import AppState
from gamedevworkstation.children import _live, process_table
from gamedevworkstation.features import kill_switch as ks

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX process trees")


@pytest.fixture
def app(tmp_path):
    ks._ACTIVE.clear()
    return AppState(db_path=tmp_path / "ks.db")


def alive(pid: int) -> bool:
    row = process_table().get(pid)
    return bool(row and _live(row[2]))


def kids(pid: int) -> list[int]:
    t = process_table()
    return [p for p, (pp, _, st) in t.items() if pp == pid and _live(st)]


async def spawn_tree(app, sid, cmd="sleep 60 & sleep 60"):
    proc = await asyncio.create_subprocess_exec("sh", "-c", cmd, start_new_session=True)
    jid = app.jobs.start(sid, "command", "fake")
    app.jobs.procs[jid] = proc
    for _ in range(100):
        if kids(proc.pid):
            break
        await asyncio.sleep(0.05)
    return proc, jid


async def test_kill_session_kills_whole_tree(app):
    s = app.store.create()
    proc, jid = await spawn_tree(app, s["id"])
    children = kids(proc.pid)
    assert children and alive(proc.pid)
    res = await ks.kill_session(app, s["id"], "test")
    assert res["left"] == []
    await asyncio.sleep(0.2)
    assert not alive(proc.pid)
    assert not any(alive(c) for c in children)
    assert app.jobs.get(jid)["status"] == "cancelled"


async def test_kill_session_reaches_a_daemonised_grandchild(app, tmp_path):
    s = app.store.create()
    pidfile = tmp_path / "gc.pid"
    py = f"import os,time;os.setsid();open({str(pidfile)!r},'w').write(str(os.getpid()));time.sleep(60)"
    proc, jid = await spawn_tree(app, s["id"], f"{sys.executable} -c \"{py}\" & sleep 60")
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text():
            break
        await asyncio.sleep(0.05)
    gc = int(pidfile.read_text())
    assert alive(gc)
    await ks.kill_session(app, s["id"], "test")
    await asyncio.sleep(0.2)
    assert not alive(gc)


async def test_kill_session_tracked_pid_and_other_session_untouched(app):
    a, b = app.store.create(), app.store.create()
    pa, _ = await spawn_tree(app, a["id"])
    pb, _ = await spawn_tree(app, b["id"])
    extra = await asyncio.create_subprocess_exec("sleep", "60", start_new_session=True)
    ks.track_pid(app, a["id"], extra.pid)
    await ks.kill_session(app, a["id"], "t")
    await asyncio.sleep(0.2)
    assert not alive(pa.pid) and not alive(extra.pid)
    assert alive(pb.pid)
    await ks.kill_session(app, b["id"], "t")


async def test_kill_session_with_nothing_running(app):
    s = app.store.create()
    res = await ks.kill_session(app, s["id"], "t")
    assert res["killed"] == [] and res["left"] == []


async def test_kill_session_ignores_sigterm(app):
    s = app.store.create()
    proc, _ = await spawn_tree(app, s["id"], "trap '' TERM; sleep 60 & sleep 60")
    ch = kids(proc.pid)
    res = await ks.kill_session(app, s["id"], "t")
    assert res["left"] == []
    await asyncio.sleep(0.2)
    assert not alive(proc.pid) and not any(alive(c) for c in ch)


async def test_halt_blocks_turns_and_tools_then_resume(app):
    s = app.store.create()
    other = app.store.create()
    proc, _ = await spawn_tree(app, other["id"])
    assert ks.turn_blocked(app, s["id"]) is None
    out = await ks.kill_all(app, "test halt")
    assert out["halted"] and out["left"] == []
    await asyncio.sleep(0.2)
    assert not alive(proc.pid)
    assert "halted" in ks.turn_blocked(app, s["id"])
    assert ks.status(app)["halted"] is True
    ks.resume(app)
    assert ks.turn_blocked(app, s["id"]) is None
    assert ks.status(app)["halted"] is False


async def test_halt_persists_across_app_restart_and_unreadable_state_fails_closed(app, tmp_path):
    await ks.kill_all(app, "x")
    app2 = AppState(db_path=tmp_path / "ks2.db")
    assert ks.is_halted(app2)
    ks.resume(app2)
    assert not ks.is_halted(AppState(db_path=tmp_path / "ks3.db"))
    ks._file().write_text("{not json")
    assert ks.is_halted(AppState(db_path=tmp_path / "ks4.db"))


async def test_pre_tool_hook_blocks_while_halted(app):
    from gamedevworkstation.agent.tools import ToolContext
    from gamedevworkstation.features.hookbus import HookEvent

    s = app.store.create()
    ks.register_hooks(app)
    ctx = ToolContext(app=app, session=s, run_id="r")
    ev = HookEvent("pre_tool", ctx, tool="Bash", args={"command": "ls"})
    assert not [r for r in await app.hooks.fire(ev, stop_on_block=True) if r.action == "block"]
    await ks.kill_all(app, "t")
    assert [r for r in await app.hooks.fire(ev, stop_on_block=True) if r.action == "block"]


async def test_routes(app):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    api = APIRouter(prefix="/api")
    f = FastAPI()
    ks.register(f, api, app)
    f.include_router(api)
    c = TestClient(f)
    assert c.get("/api/kill-switch").json()["halted"] is False
    assert c.post("/api/kill-switch", json={"action": "bogus"}).status_code == 422
    assert c.post("/api/kill-switch", json={"action": "halt"}).json()["halted"] is True
    assert c.get("/api/kill-switch").json()["halted"] is True
    assert c.post("/api/kill-switch", json={"action": "resume"}).json()["halted"] is False


async def test_halt_survives_deleting_or_editing_the_state_file(app, tmp_path):
    await ks.kill_all(app, "x")
    for tamper in (lambda: ks._file().unlink(), lambda: ks._file().write_text('{"halted": false}'),
                   lambda: ks._file().write_text("{nope")):
        tamper()
        assert ks.is_halted(AppState(db_path=tmp_path / "ks.db")), tamper  # the database still says halted
    app2 = AppState(db_path=tmp_path / "ks.db")
    ks.resume(app2)
    assert not ks.is_halted(AppState(db_path=tmp_path / "ks.db"))


def _orphan_pids(tag: str) -> list[int]:
    import subprocess

    out = subprocess.run(["pgrep", "-f", tag], capture_output=True, text=True).stdout.split()
    return [int(x) for x in out if int(x) != os.getpid() and alive(int(x))]


async def _spawn_marked(sid, cmd, mark_sid=None):
    env = {**os.environ, **ks.agent_env_marker(mark_sid or sid)}
    return await asyncio.create_subprocess_exec("sh", "-c", cmd, env=env, start_new_session=True)


def test_agent_env_marker_is_stable_per_session_and_unique():
    a, b = ks.agent_env_marker("s1"), ks.agent_env_marker("s2")
    assert set(a) == {"GDW_SESSION_MARK"} and a == ks.agent_env_marker("s1") and a != b
    assert len(a["GDW_SESSION_MARK"]) >= 20


DAEMON_PY = ("import os,sys,time\n"
             "if os.fork()==0:\n"
             "    os.setsid()\n"
             "    time.sleep(60)\n")  # double-ish fork + setsid: reparented, own session and group


async def _wait_for(tag: str, n: int = 1):
    for _ in range(100):
        if len(_orphan_pids(tag)) >= n:
            return
        await asyncio.sleep(0.05)


async def test_kill_session_reaches_a_reparented_orphan_in_the_same_group(app):
    s = app.store.create()
    sid = s["id"]
    proc = await _spawn_marked(sid, "(sleep 30123 &); sleep 30124")
    app.jobs.procs[app.jobs.start(sid, "command", "fake")] = proc
    await _wait_for("sleep 3012[34]", 2)
    orphan = _orphan_pids("^sleep 30123")
    assert orphan and process_table()[orphan[0]][0] != proc.pid  # reparented away from the tree
    assert ks._snapshot({proc.pid}).keys() >= set(orphan)
    res = await ks.kill_session(app, sid, "test")
    assert res["left"] == []
    await asyncio.sleep(0.2)
    assert _orphan_pids("sleep 3012[34]") == []


async def test_kill_session_reaches_an_orphan_in_its_own_group_same_session(app):
    s = app.store.create()["id"]
    proc = await _spawn_marked(s, "set -m; (sleep 30150 &); sleep 30151")
    app.jobs.procs[app.jobs.start(s, "command", "fake")] = proc
    await _wait_for("sleep 3015[01]", 2)
    orphan = _orphan_pids("^sleep 30150")
    assert orphan and process_table()[orphan[0]][1] != proc.pid
    assert (await ks.kill_session(app, s, "test"))["left"] == []
    await asyncio.sleep(0.2)
    assert _orphan_pids("sleep 3015[01]") == []


async def test_kill_session_reaches_a_setsid_daemon_by_marker(app):
    s = app.store.create()["id"]
    proc = await _spawn_marked(s, f"{sys.executable} -c '{DAEMON_PY}' tagdaemon30160; sleep 30161")
    app.jobs.procs[app.jobs.start(s, "command", "fake")] = proc
    daemon: list[int] = []
    for _ in range(100):  # the shell itself matches too: wait for the double-forked daemon (slow CI runners)
        daemon = [p for p in _orphan_pids("tagdaemon30160") if p != proc.pid and os.getsid(p) != os.getsid(proc.pid)]
        if daemon:
            break
        await asyncio.sleep(0.1)
    assert daemon, "daemon did not start"
    t = process_table()
    assert t[daemon[0]][1] != proc.pid and os.getsid(daemon[0]) != os.getsid(proc.pid)  # escaped group and session
    assert ks._snapshot({proc.pid}).keys().isdisjoint(daemon)  # the tree alone doesn't see it
    res = await ks.kill_session(app, s, "test")
    assert res["left"] == []
    await asyncio.sleep(0.2)
    assert _orphan_pids("tagdaemon30160") == []


async def test_marker_kill_spares_other_sessions_and_unmarked_processes(app):
    s1, s2 = app.store.create()["id"], app.store.create()["id"]
    mine = await _spawn_marked(s1, f"{sys.executable} -c '{DAEMON_PY}' tagmine30170; sleep 30171")
    other = await _spawn_marked(s2, f"{sys.executable} -c '{DAEMON_PY}' tagother30172; sleep 30173")
    app.jobs.procs[app.jobs.start(s1, "command", "x")] = mine
    await _wait_for("tagmine30170", 1)
    await _wait_for("tagother30172", 1)
    try:
        assert (await ks.kill_session(app, s1, "test"))["left"] == []
        await asyncio.sleep(0.2)
        assert _orphan_pids("tagmine30170") == [] and _orphan_pids("tagother30172") != []
        assert alive(other.pid)
    finally:
        ks.track_pid(app, s2, other.pid)
        await ks.kill_session(app, s2, "cleanup")
        await asyncio.sleep(0.2)
        assert _orphan_pids("tagother30172") == []
        with contextlib.suppress(ProcessLookupError):
            other.kill()


async def test_kill_all_sweeps_every_marked_process(app):
    s = app.store.create()["id"]
    proc = await _spawn_marked(s, f"{sys.executable} -c '{DAEMON_PY}' tagall30180; sleep 30181")
    await _wait_for("tagall30180", 1)
    assert _orphan_pids("tagall30180")
    ks.track_pid(app, s, proc.pid)  # macOS hides the env of /bin/sh, so the shell itself is a registered root
    out = await ks.kill_all(app, "test")
    await asyncio.sleep(0.2)
    try:
        assert out["left"] == [] and _orphan_pids("tagall30180") == []
    finally:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        ks.resume(app)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS responsibility attribution")
def test_a_process_that_sheds_the_marker_and_detaches_is_still_found(tmp_path):
    """Red team rt10: `env -u GDW_SESSION_MARK python -c 'os.setsid(); ...'` escaped every sweep."""
    import subprocess
    import time as _t

    from gamedevworkstation.features import kill_switch as ks

    code = "import os,sys,time\nif os.fork()==0:\n os.setsid()\n print(os.getpid(),flush=True)\n time.sleep(30)\n"
    p = subprocess.Popen([sys.executable, "-c", code], cwd=tmp_path, stdout=subprocess.PIPE,
                         env={k: v for k, v in os.environ.items() if k != ks.MARK_VAR})
    child = int(p.stdout.readline())
    p.wait()
    try:
        for _ in range(20):
            if child in ks._escaped([str(tmp_path)]):
                break
            _t.sleep(0.1)
        assert child in ks._escaped([str(tmp_path)])
        assert child not in ks._escaped([str(tmp_path / "elsewhere")])
    finally:
        os.kill(child, 9)


# --- r2-04: an escaped process that also chdir()s away from the project -----------------------------------------

_ESCAPE_PY = ("import os,sys,time\nif os.fork()==0:\n os.setsid()\n os.chdir('/')\n print(os.getpid(),flush=True)\n"
              " time.sleep(40)\n")


def _escape(extra_env=None):
    import subprocess
    env = {k: v for k, v in os.environ.items() if k != ks.MARK_VAR}
    env.update(extra_env or {})
    p = subprocess.Popen([sys.executable, "-c", _ESCAPE_PY], cwd="/", stdout=subprocess.PIPE, env=env)
    child = int(p.stdout.readline())
    p.wait()
    return child


def _gone(pid, wait=2.0):
    import time as _t
    end = _t.time() + wait
    while _t.time() < end:
        if not alive(pid):
            return True
        _t.sleep(0.1)
    return not alive(pid)


def _reap(*pids):
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, 9)


darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="macOS responsibility attribution")


@darwin_only
async def test_kill_session_catches_a_detached_process_that_chdir_d_away(app):
    a = app.store.create()["id"]
    ks.agent_env_marker(a)
    await asyncio.sleep(0.2)
    child = _escape()
    try:
        res = await ks.kill_session(app, a, "test")
        assert child in res["killed"] and res["left"] == [] and _gone(child)
    finally:
        _reap(child)


@darwin_only
async def test_kill_session_leaves_a_detached_process_that_may_be_another_sessions(app):
    import subprocess
    a, b = app.store.create()["id"], app.store.create()["id"]
    ks.agent_env_marker(a)
    ks.agent_env_marker(b)
    b_agent = subprocess.Popen(["sleep", "40"])  # session b still has an agent running
    ks.track_pid(app, b, b_agent.pid)
    await asyncio.sleep(0.2)
    child = _escape()
    try:
        res = await ks.kill_session(app, a, "test")
        assert child not in res["killed"] and child in res.get("unattributed", []) and alive(child)
        # a process of ours that carries our own session's values is attributed even while another session runs
        mine = _escape({"ANTHROPIC_BASE_URL": f"http://127.0.0.1:1/broker/anthropic/{b}"})
        ks.agent_env_marker(a)
        res = await ks.kill_session(app, a, "test")
        assert mine not in res["killed"] and alive(mine)  # it names session b: never ours
        res = await ks.kill_session(app, b, "test")
        assert mine in res["killed"] and _gone(mine)
    finally:
        _reap(child, b_agent.pid)


@darwin_only
async def test_kill_session_ignores_detached_processes_older_than_its_agents_and_finished_sessions(app):
    a, b = app.store.create()["id"], app.store.create()["id"]
    old = _escape()  # started before session a's agents
    await asyncio.sleep(0.2)
    ks.agent_env_marker(b)
    ks._close_span(b)  # b's agents are over: no longer ambiguous
    ks.agent_env_marker(a)
    await asyncio.sleep(0.2)
    new = _escape()
    try:
        res = await ks.kill_session(app, a, "test")
        assert new in res["killed"] and _gone(new)
        assert old not in res["killed"] and alive(old)
    finally:
        _reap(old, new)


async def test_kill_session_revokes_egress_credentials(app):
    """Round 3: ending a session must revoke its broker placeholders and proxy login (the GUIDE promises it).
    Before the fix nothing called agent_launch.end_session, so placeholders stayed live for their full TTL."""
    revoked: list[str] = []

    class FakeProxy:
        def end_session(self, sid):  # what agent_launch.end_session calls
            revoked.append(sid)

    app.egress_proxy = FakeProxy()
    s = app.store.create()
    await ks.kill_session(app, s["id"], "test")
    assert revoked == [s["id"]]


# --- r3: a NESTED daemon whose parent is still alive at the first scan (so it is not yet ppid==1) ---------------

@darwin_only
async def test_kill_all_reaps_a_nested_daemon_that_reparents_during_the_halt(app, tmp_path):
    """Round 3 (white-box): `_escaped` only sees ppid==1 processes. A grandchild whose escaped parent is still
    alive at scan time is missed; it reparents to launchd only once the halt kills the parent. kill_all now retries
    the escaped-sweep so the reparented grandchild is reaped instead of surviving the halt."""
    import subprocess
    gcf = tmp_path / "gc.pid"
    # outer: setsid + chdir + shed marker, fork a grandchild that does the same, then outer stays alive (sleep).
    code = ("import os,sys,time\n"
            "if os.fork()==0:\n"
            " os.setsid(); os.chdir('/')\n"
            " if os.fork()==0:\n"
            "  os.setsid(); os.chdir('/')\n"
            f"  open({str(gcf)!r},'w').write(str(os.getpid()))\n"
            "  time.sleep(40)\n"
            " else:\n"
            "  time.sleep(40)\n")  # outer stays alive, so the grandchild is ppid=outer (not 1) at scan time
    p = subprocess.Popen([sys.executable, "-c", code], cwd="/", env={k: v for k, v in os.environ.items()
                                                                     if k != ks.MARK_VAR})
    p.wait()
    for _ in range(100):
        if gcf.exists() and gcf.read_text():
            break
        await asyncio.sleep(0.05)
    gc = int(gcf.read_text())
    try:
        assert alive(gc)
        await ks.kill_all(app, "test halt")
        assert _gone(gc, wait=3.0), "nested daemon survived the global halt"
    finally:
        _reap(gc)
    ks.resume(app)
