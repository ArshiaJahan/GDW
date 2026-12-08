"""Kill switch: stop a session (or everything) and kill the whole process tree it started.

`kill_session(app, sid, reason)`: before stopping anything, snapshot the processes the session owns
(its Claude Code CLI, the running jobs' processes: agent commands, Codex CLI, Unity batchmode,
ComfyUI batch runs, subagent jobs, plus any pid registered with `track_pid`) and every descendant of
them (found by the parent tree, so a shell's `&` background jobs and a Unity editor started from a
script are included even if they moved to a group of their own). Then the normal Stop path runs
(AgentRunner.stop: main task, subagents, jobs, approvals; ClaudeCode.close_session), then whatever
is still alive from the snapshot gets SIGTERM, a short grace, SIGKILL, and the result is verified
(a pid counts as the same process only while its start time matches, so a reused pid is never hit).
Returns {"session", "stopped", "killed": [pid], "left": [pid]}; `left` should be empty.

`kill_all(app, reason)` does that for every session, every job (also those without a session) and
every subagent, then ends every process group GDW registered (children.CHILDREN: PTYs, MCP stdio
servers, ...) and sets the global halt flag: new turns are refused until `resume(app)`.
The flag is saved in data_dir/kill_switch.json and a file that can't be read counts as halted.

`turn_blocked(app, sid)` is the one question the turn start asks: halted, or the session's trip-wire
tripped (features/honeytokens). While halted a pre_tool hook (register_hooks) also refuses every tool.

Daemonized descendants (`(sleep 301 &)`: reparented to init, so the parent tree no longer reaches them) are
found by a marker: `agent_env_marker(sid)` returns {"GDW_SESSION_MARK": "<random>"} for the lead to merge into
the environment of every agent subprocess (Claude Code CLI, Codex, job commands, builtin Bash). Children inherit
it, so after the stop every process whose environment carries the session's mark is killed too (Linux:
/proc/*/environ; macOS: `ps -E`), together with its process group, in a loop until none is left. Orphans that
keep the tree's process group or session are found by those ids (the usual `(cmd &)` daemon); only a process that
also calls setsid() depends on the marker, and macOS hides the environment of SIP-protected binaries such as
/bin/sh and /bin/sleep (their orphans are found through the group/session, not the env). `left` also
lists marked processes that survived. Processes that also shed the marker and detach (macOS) are found among the
detached processes this app is responsible for (_escaped) and attributed to the session by what survives an
escape: its folders (cwd), session-specific values left in their environment, or having started after the session's
agents launched while no other session had agents running (_attribute); never by cwd alone, and ones that may belong
to another session are left (reported as "unattributed") for kill_all. kill_all sweeps every marked process (any session). Windows has no
environment scan here and no Job Object binding: only the parent tree and registered pids are reached.

Routes (register): GET /api/kill-switch, POST /api/kill-switch {"action": "halt"|"resume"}.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any

from ..children import (
    CHILDREN,
    _descends_from,
    _live,
    _protected,
    _same_start,
    _sid,
    process_table,
    start_time,
)
from ..config import data_dir
from ..procs import SIGKILL, SIGTERM, WINDOWS, kill_group

if TYPE_CHECKING:
    from fastapi import APIRouter, FastAPI

    from ..app import AppState

log = logging.getLogger(__name__)

STATE_KEY = "_kill_switch"
PIDS_KEY = "_kill_switch_pids"
TERM_GRACE_S = 1.5
KILL_WAIT_S = 1.5
STEP_TIMEOUT_S = 8.0


# ------------------------------------------------------------------ session marker (finds daemonized descendants)

MARK_VAR = "GDW_SESSION_MARK"
_PROC_TOKEN = secrets.token_hex(8)  # one per server run; marks of an earlier run are still swept by kill_all
_MARKS: dict[str, str] = {}


def session_mark(sid: str) -> str:
    """The unguessable marker value of one session (stable for this server run)."""
    m = _MARKS.get(sid)
    if m is None:
        m = _MARKS[sid] = f"gdw.{_PROC_TOKEN}.{secrets.token_hex(8)}"
    return m


# sid -> [[start, end|None], ...]: spans of time in which the session had agents running (opened when an agent
# subprocess is launched, closed when kill_session finishes). Lets kill_session tell whose a detached leftover is.
_ACTIVE: dict[str, list[list[float | None]]] = {}


def _open_span(sid: str) -> None:
    spans = _ACTIVE.setdefault(sid, [])
    if not spans or spans[-1][1] is not None:
        spans.append([time.time(), None])


def _close_span(sid: str) -> None:
    for sp in _ACTIVE.get(sid, ()):
        if sp[1] is None:
            sp[1] = time.time()


def agent_env_marker(sid: str) -> dict[str, str]:
    """{"GDW_SESSION_MARK": value}: merge into the env of every agent subprocess of session `sid`."""
    _open_span(sid)
    return {MARK_VAR: session_mark(sid)}


def _marked_pids(mark: str | None = None) -> set[int]:
    """Pids (any ancestry) whose environment carries GDW_SESSION_MARK=<mark> (mark None: any mark).
    Our own process is never included. Only same-user processes can be read."""
    needle = f"{MARK_VAR}={mark}" if mark else f"{MARK_VAR}="
    me = os.getpid()
    out: set[int] = set()
    if WINDOWS:
        return out
    if sys.platform.startswith("linux"):
        nb = needle.encode()
        try:
            names = os.listdir("/proc")
        except OSError:
            return out
        for n in names:
            if not n.isdigit() or int(n) == me:
                continue
            try:
                with open(f"/proc/{n}/environ", "rb") as fh:
                    if nb in fh.read(1 << 20):
                        out.add(int(n))
            except OSError:
                continue
        return out
    try:  # macOS / BSD: the environment is appended to the command line by -E
        r = subprocess.run(["ps", "-E", "-ww", "-o", "pid=,command=", "-ax"], capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return out
    for line in r.stdout.splitlines():
        if needle in line:
            head = line.strip().split(None, 1)[0]
            if head.isdigit() and int(head) != me:
                out.add(int(head))
    return out


# ------------------------------------------------------------------ halted flag


def _file():
    return data_dir() / "kill_switch.json"


DB_KEY = "guardrails:halt"


def _db_state(app) -> dict | None:
    """The copy of the flag in the app database (an agent that deletes or edits kill_switch.json can't undo a halt)."""
    try:
        v = app.db.kv_get(DB_KEY)
        return v if isinstance(v, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _state(app) -> dict:
    st = app.__dict__.get(STATE_KEY)
    if st is None:
        dbs = _db_state(app)
        try:
            raw = json.loads(_file().read_text(encoding="utf-8"))
            st = {"halted": bool(raw.get("halted")), "reason": str(raw.get("reason") or ""), "at": raw.get("at")}
        except FileNotFoundError:
            st = {"halted": False, "reason": "", "at": None}
        except (OSError, ValueError, AttributeError):
            st = {"halted": True, "reason": "kill-switch state unreadable; failing closed", "at": time.time()}
        if dbs and dbs.get("halted") and not st["halted"]:  # file missing or edited, database says halted
            st = {"halted": True, "reason": str(dbs.get("reason") or "kill switch"), "at": dbs.get("at")}
        app.__dict__[STATE_KEY] = st
    return st


def _save(app) -> None:
    try:
        st = _state(app)
        app.db.kv_set(DB_KEY, {"halted": bool(st["halted"]), "reason": st["reason"], "at": st["at"]})
    except Exception:
        log.warning("could not persist the kill-switch state in the database", exc_info=True)
    try:
        _file().parent.mkdir(parents=True, exist_ok=True)
        tmp = _file().with_suffix(".tmp")
        tmp.write_text(json.dumps(_state(app)), encoding="utf-8")
        os.replace(tmp, _file())
    except OSError:
        log.warning("could not persist the kill-switch state", exc_info=True)


def is_halted(app) -> bool:
    return bool(_state(app)["halted"])


def status(app) -> dict:
    st = _state(app)
    return {"halted": bool(st["halted"]), "reason": st["reason"], "at": st["at"], "running": _running_count(app)}


def turn_blocked(app, sid: str) -> str | None:
    """Why `sid` may not start a turn right now (global halt, or its own tripped trip-wire), else None."""
    if is_halted(app):
        return f"GameDevWorkstation is halted ({_state(app)['reason'] or 'kill switch'}). Resume it to continue."
    from . import honeytokens

    return honeytokens.turn_blocked(app, sid)


def resume(app) -> dict:
    """The user re-enabled turns. Does not clear per-session trip-wires."""
    st = _state(app)
    st.update(halted=False, reason="", at=None)
    _save(app)
    app.bus.publish("security.resumed", {})
    return status(app)


# ------------------------------------------------------------------ process bookkeeping


def track_pid(app, sid: str, pid: int) -> None:
    """Register a process a session started somewhere the kill switch can't see otherwise."""
    app.__dict__.setdefault(PIDS_KEY, {}).setdefault(sid, set()).add(int(pid))


def _cc(app):
    return app.extensions.get("claude_code")


def _job_rows(app, sid: str | None = None) -> list[dict]:
    sql = "SELECT id, session_id FROM jobs WHERE status IN ('running','queued')"
    args: list = []
    if sid is not None:
        sql += " AND session_id=?"
        args.append(sid)
    try:
        return app.db.all(sql, args)
    except Exception:  # noqa: BLE001
        return []


def _running_count(app) -> int:
    cc = _cc(app)
    return (len([1 for t in app.runner.running.values() if not t.done()])
            + len(_job_rows(app)) + (sum(1 for p in cc.procs.values() if p.alive) if cc else 0))


def _roots(app, sid: str) -> set[int]:
    """Pids the session owns directly."""
    pids: set[int] = set(app.__dict__.get(PIDS_KEY, {}).get(sid, ()))
    cc = _cc(app)
    if cc and (p := cc.procs.get(sid)) is not None:
        try:
            pids.add(int(p.proc.pid))
        except (AttributeError, TypeError, ValueError):
            pass
    for j in _job_rows(app, sid):
        proc = app.jobs.procs.get(j["id"])
        if proc is not None and proc.returncode is None:
            pids.add(proc.pid)
    return pids


# ------------------------------------------------------------------ escaped processes (macOS)
# An agent can drop GDW_SESSION_MARK from its environment and setsid() away from its group: the marker and the
# group/session sweeps then miss it (red team rt10). macOS still records the app *responsible* for every process
# it spawned, and a process can't change that. Detached (ppid 1) processes GDW's app is responsible for, started
# after GDW, are agent leftovers.

_RESP = None


def _responsible(pid: int) -> int | None:
    global _RESP
    if sys.platform != "darwin":
        return None
    try:
        if _RESP is None:
            import ctypes

            fn = ctypes.CDLL("/usr/lib/system/libquarantine.dylib").responsibility_get_pid_responsible_for_pid
            fn.restype, fn.argtypes = ctypes.c_int, [ctypes.c_int]
            _RESP = fn
        r = int(_RESP(int(pid)))
    except Exception:  # noqa: BLE001 — older macOS: no attribution, the other sweeps still run
        return None
    return r if r > 0 else None


def _cwd(pid: int) -> str | None:
    """A process's working directory (macOS libproc PROC_PIDVNODEPATHINFO)."""
    try:
        import ctypes

        lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        buf = ctypes.create_string_buffer(2352)
        if lib.proc_pidinfo(int(pid), 9, ctypes.c_uint64(0), buf, 2352) <= 0:
            return None
        return buf.raw[152:152 + 1024].split(b"\0", 1)[0].decode("utf-8", "replace") or None
    except Exception:  # noqa: BLE001
        return None


def _escaped(roots: list[str] | None = None) -> set[int]:
    """Detached processes GDW's app is responsible for, started after this backend (roots: only those whose
    working directory is inside one of them)."""
    if sys.platform != "darwin":
        return set()
    me = os.getpid()
    owner = _responsible(me)
    since = start_time(me)
    if not owner or since is None:
        return set()
    table = process_table()
    ancestors, p = set(), me
    while p in table and p not in ancestors and p > 1:
        ancestors.add(p)
        p = table[p][0]
    real_roots = [os.path.realpath(r) for r in roots or []]
    out: set[int] = set()
    for pid, row in table.items():
        if pid in ancestors or pid == owner or row[0] != 1 or not _live(row[2]):
            continue
        if _responsible(pid) != owner:
            continue
        began = start_time(pid)
        if began is None or began < since:
            continue
        if real_roots:
            cwd = _cwd(pid)
            if not cwd or not any(os.path.realpath(cwd) == r or os.path.realpath(cwd).startswith(r + os.sep)
                                  for r in real_roots):
                continue
        out.add(pid)
    return out


def _session_dirs(app, sid: str) -> list[str]:
    out: list[str] = []
    try:
        s = app.store.get(sid) or {}
        if s.get("folder"):
            out.append(str(s["folder"]))
        out.append(str(app.worktrees_root(sid)))
    except Exception:  # noqa: BLE001
        pass
    return out


def _env_text(pid: int) -> str:
    """The process's environment as one string (macOS `ps -E`; empty where it can't be read, e.g. SIP binaries)."""
    try:
        r = subprocess.run(["ps", "-E", "-ww", "-o", "command=", "-p", str(int(pid))], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=5, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout


def _sid_needles(sid: str) -> list[str]:
    """Strings that only appear in the environment of an agent of session `sid` (its own temp / data folder, its
    key-broker base URL). A hijacked agent that drops the marker usually still carries them."""
    from urllib.parse import quote

    q = quote(sid, safe="")
    return [f"claude_code/{sid}/", f"claude_code/{sid} ", f"/broker/anthropic/{q}", f"/broker/openai/{q}",
            f"/broker/claude_oauth/{q}"]


def _known_sids(app, extra: set[str] = frozenset()) -> set[str]:  # type: ignore[assignment]
    sids = set(_ACTIVE) | set(_MARKS) | set(app.__dict__.get(PIDS_KEY, {})) | set(extra)
    try:
        sids |= set(app.runner.running)
    except Exception:  # noqa: BLE001
        pass
    return sids


def _present(app, sid: str) -> bool:
    """Does the session still have anything of its own alive (a running turn, a registered or marked process)?"""
    try:
        t = app.runner.running.get(sid)
        if t is not None and not t.done():
            return True
    except Exception:  # noqa: BLE001
        pass
    table = process_table()
    if any(p in table and _live(table[p][2]) for p in _roots(app, sid)):
        return True
    return bool(sid in _MARKS and _marked_pids(_MARKS[sid]))


def _was_active(sid: str, t: float) -> bool:
    return any(a <= t and (b is None or b >= t) for a, b in _ACTIVE.get(sid, ()))


def _attribute(app, sid: str, pid: int, dirs: list[str], launched: float | None, others: set[str]) -> bool | None:
    """Does the detached process `pid` belong to session `sid`? True / False, or None when it can't be told.
    Never by cwd alone (an agent can chdir anywhere): (1) its cwd is in the session's folders, (2) its environment names
    this session (not another one), (3) it started after this session's agents launched and no other session had agents
    running at that moment."""
    cwd = _cwd(pid)
    if cwd:
        real = os.path.realpath(cwd)
        if any(real == os.path.realpath(d) or real.startswith(os.path.realpath(d) + os.sep) for d in dirs):
            return True
    env = _env_text(pid)
    if env:
        if any(n in env for n in _sid_needles(sid)):
            return True
        if any(n in env for o in others for n in _sid_needles(o)):
            return False
    began = start_time(pid)
    if began is None or launched is None or began < launched:
        return False
    if any(_was_active(o, began) for o in others):
        return None  # another session's agents were running too: not ours to kill on a guess
    return True


def _escaped_for_session(app, sid: str, snap: dict[int, float | None]) -> tuple[set[int], set[int]]:
    """(detached processes of session `sid` that shed the marker, ones that may be another session's or ours)."""
    cands = _escaped()
    if not cands:
        return set(), set()
    starts = [t for t in [*(sp[0] for sp in _ACTIVE.get(sid, ())), *(snap.values())] if t is not None]
    launched = min(starts) if starts else None
    others = _known_sids(app) - {sid}
    for o in others:  # a session whose agents are all gone ends its open span (as of now: the safe direction)
        if any(sp[1] is None for sp in _ACTIVE.get(o, ())) and not _present(app, o):
            _close_span(o)
    mine: set[int] = set()
    unsure: set[int] = set()
    dirs = _session_dirs(app, sid)
    for pid in cands:
        v = _attribute(app, sid, pid, dirs, launched, others)
        (mine if v else unsure if v is None else set()).add(pid)
    return mine, unsure


def _snapshot(roots: set[int], mark: str | None = None) -> dict[int, float | None]:
    """pid -> start time, for the roots and all their descendants (parent tree), plus every process carrying
    the session marker `mark` (daemonized orphans no longer in the tree)."""
    if WINDOWS:
        return {p: None for p in roots}
    table = process_table()
    mine = os.getpid()
    out: dict[int, float | None] = {}
    extra = _marked_pids(mark) if mark else set()
    tree = set(roots) | extra | {p for p in table if any(_descends_from(p, r, table) for r in roots)}
    tree = {p for p in tree if p in table}
    # Reparented orphans (`(sleep 301 &)`) keep their process group and session: add every process that shares
    # one with the tree (never our own or our parent's group / session). A process that setsid()s away is only
    # found by the marker env var, and macOS hides the environment of SIP-protected binaries (sh, sleep).
    protected = _protected()
    groups = {table[p][1] for p in tree} - protected
    try:
        my_sid = os.getsid(0)
    except OSError:
        my_sid = None
    sids = {x for x in (_sid(p) for p in tree) if x not in (None, 0, 1, my_sid)}
    for p, row in table.items():
        if p in tree:
            continue
        if row[1] in groups or (sids and _sid(p) in sids):
            tree.add(p)
    for pid in tree:
        if pid != mine and _live(table[pid][2]):
            out[pid] = start_time(pid)
    return out


def _alive(snap: dict[int, float | None]) -> list[int]:
    """The snapshot's pids still running as the *same* process."""
    if WINDOWS:
        from ..procs import pid_exists

        return [p for p in snap if pid_exists(p)]
    table = process_table()
    out = []
    for pid, began in snap.items():
        row = table.get(pid)
        if row and _live(row[2]) and (began is None or _same_start(start_time(pid), began)):
            out.append(pid)
    return out


def _signal(snap: dict[int, float | None], pids: list[int], sig: int, marked: frozenset[int] = frozenset()) -> None:
    protected = _protected()
    if WINDOWS:
        for pid in pids:
            try:
                kill_group(pid, sig)
            except (ProcessLookupError, OSError):
                pass
        return
    table = process_table()
    for pid in pids:
        row = table.get(pid)
        if not row or (snap.get(pid) is not None and not _same_start(start_time(pid), snap.get(pid))):
            continue  # gone, or the number was reused
        pgid = row[1]
        try:
            if pid in marked and pgid not in protected and pgid != pid:
                try:
                    os.killpg(pgid, sig)  # a marked process in a group of ours-to-kill: the whole group
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            if pgid == pid and pgid not in protected:
                os.killpg(pgid, sig)  # a group leader we started: its whole group
            else:
                os.kill(pid, sig)
            if sig == signal.SIGTERM:
                os.kill(pid, signal.SIGCONT)  # stopped processes can't act on SIGTERM
        except (ProcessLookupError, PermissionError, OSError):
            pass


async def _sweep(snap: dict[int, float | None], marked: frozenset[int] = frozenset()) -> tuple[list[int], list[int]]:
    """Terminate what is left of the snapshot. Returns (pids that needed ending, pids still alive)."""
    alive = await asyncio.to_thread(_alive, snap)
    if not alive:
        return [], []
    seen = list(alive)
    await asyncio.to_thread(_signal, snap, alive, SIGTERM, marked)
    deadline = time.monotonic() + TERM_GRACE_S
    while alive and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        alive = await asyncio.to_thread(_alive, snap)
    if alive:
        # Kill in a loop: a shell may spawn one more child between the scan and the signal.
        deadline = time.monotonic() + KILL_WAIT_S
        while alive and time.monotonic() < deadline:
            await asyncio.to_thread(_signal, snap, alive, SIGKILL, marked)
            await asyncio.sleep(0.05)
            alive = await asyncio.to_thread(_alive, snap)
    return seen, alive


async def _sweep_marked(mark: str | None, killed: list[int], left: list[int]) -> tuple[list[int], list[int]]:
    """Repeat marker scans after the main sweep: a dying process can spawn one more child. Returns the
    merged (killed, left); `left` is what the last scan still found alive."""
    seen = set(killed)
    left = list(left)
    for _ in range(4):
        pids = await asyncio.to_thread(_marked_pids, mark)
        if not pids:
            return sorted(seen), []
        snap = {p: await asyncio.to_thread(start_time, p) for p in pids}
        got, left = await _sweep(snap, frozenset(pids))
        seen |= set(got)
    left = sorted(await asyncio.to_thread(_marked_pids, mark))
    return sorted(seen), left


async def _step(label: str, coro: Any) -> Any:
    """One stop step; a failing or hanging one must not keep the others from running."""
    try:
        return await asyncio.wait_for(coro, STEP_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("kill switch: %s failed", label, exc_info=True)
        return None


# ------------------------------------------------------------------ kill


async def kill_session(app, sid: str, reason: str = "") -> dict:
    """Stop one session and kill every process it started (see the module docstring)."""
    mark = session_mark(sid) if sid in _MARKS else None
    snap = await asyncio.to_thread(lambda: _snapshot(_roots(app, sid), mark))
    stopped = await _step("runner.stop", app.runner.stop(sid))
    if (cc := _cc(app)) is not None:
        await _step("claude_code.close_session", cc.close_session(sid))
    for j in _job_rows(app, sid):  # anything runner.stop's kinds don't cover (comfy batch, elevenlabs, ...)
        await _step("jobs.cancel", app.jobs.cancel(j["id"]))
    if mgr := app.extensions.get("subagents"):
        await _step("subagents.stop_session", mgr.stop_session(sid))
    # Processes that appeared while we were stopping: add the new descendants of the old roots.
    snap = {**await asyncio.to_thread(lambda: _snapshot(set(snap), mark)), **snap}
    # Processes that shed the marker, setsid()'d and may have chdir()'d away: found among the detached processes the
    # app is responsible for and attributed to this session without relying on cwd (see _attribute).
    esc, unsure = await asyncio.to_thread(_escaped_for_session, app, sid, snap)
    snap.update({p: start_time(p) for p in esc})
    killed, left = await _sweep(snap, frozenset(await asyncio.to_thread(_marked_pids, mark)) if mark else frozenset())
    if mark:  # orphans that appeared or reparented meanwhile: sweep by marker until none is left
        killed, left = await _sweep_marked(mark, killed, left)
    app.__dict__.get(PIDS_KEY, {}).pop(sid, None)
    # Release the session's egress credentials: proxy login + broker placeholders (and close open tunnels). The
    # GUIDE promises "ending a session closes its connections"; this is where it actually happens.
    try:
        from . import agent_launch

        agent_launch.end_session(app, sid)
    except Exception:  # noqa: BLE001 — never let credential cleanup block the stop
        log.warning("kill switch: end_session cleanup failed for %s", sid, exc_info=True)
    _close_span(sid)
    res = {"session": sid, "stopped": bool(stopped), "killed": killed, "left": left, "reason": reason}
    if unsure := sorted(p for p in unsure if p not in set(killed)):
        res["unattributed"] = unsure  # detached leftovers that may belong to another session: only kill_all ends them
        log.warning("kill switch: detached processes not attributed to session %s were left: %s", sid, unsure)
    app.bus.publish("security.kill", res, sid)
    if left:
        log.error("kill switch: processes still alive for session %s: %s", sid, left)
    return res


async def kill_all(app, reason: str = "kill switch") -> dict:
    """Halt GameDevWorkstation: stop every session, subagent and job, end every registered process
    group, and refuse new turns until `resume`."""
    st = _state(app)
    st.update(halted=True, reason=reason, at=time.time())  # first, so no turn starts meanwhile
    _save(app)
    sids = set(app.runner.running) | set(app.__dict__.get(PIDS_KEY, {}))
    if cc := _cc(app):
        sids |= set(cc.procs)
    jobs = _job_rows(app)
    sids |= {j["session_id"] for j in jobs if j["session_id"]}
    results = [await kill_session(app, sid, reason) for sid in sorted(sids)]
    for j in _job_rows(app):  # jobs that belong to no session
        await _step("jobs.cancel", app.jobs.cancel(j["id"]))
    if mgr := app.extensions.get("subagents"):
        for sub in list(getattr(mgr, "subs", {}).values()):
            await _step("subagent.stop", mgr.stop(sub.id))
    groups = await asyncio.to_thread(CHILDREN.terminate_all)
    _, marked_left = await _sweep_marked(None, [], [])  # every marked process of any session / earlier run
    # Detached leftovers that shed the marker. A nested daemon is only ppid==1 (and so visible to _escaped) once
    # its parent dies, which happens during the sweeps above; reparenting can lag, so retry until a pass is clean.
    for _ in range(5):
        escaped = await asyncio.to_thread(_escaped)
        if not escaped:
            break
        _, esc_left = await _sweep({p: start_time(p) for p in escaped})
        marked_left = [*marked_left, *esc_left]
        await asyncio.sleep(0.1)
    out = {"halted": True, "sessions": results, "groups": groups,
           "left": sorted({p for r in results for p in r["left"]} | set(groups.get("left", [])) | set(marked_left))}
    app.bus.publish("security.halted", {"reason": reason, "sessions": sorted(sids), "left": out["left"]})
    return out


# ------------------------------------------------------------------ hook + routes


def _pre_tool(ev) -> Any:
    from .hookbus import HookResult

    if is_halted(ev.ctx.app):
        return HookResult("block", reason="GameDevWorkstation is halted by the kill switch.", gate="kill_switch")
    return None


def register_hooks(app) -> None:
    app.hooks.register("pre_tool", "kill_switch", _pre_tool, order=-200, fail="closed")


def register(app_: FastAPI, api: APIRouter, S: AppState) -> None:
    from fastapi import Body, HTTPException

    register_hooks(S)

    @api.get("/kill-switch")
    async def kill_status() -> dict:
        return status(S)

    @api.post("/kill-switch")
    async def kill_action(body: dict = Body(...)) -> dict:
        action = body.get("action")
        if action == "halt":
            res = await kill_all(S, str(body.get("reason") or "Stopped by you"))
            return {**status(S), "result": res}
        if action == "resume":
            return resume(S)
        raise HTTPException(422, "action must be 'halt' or 'resume'")
