"""Safety guardrails: the one place that wires the guardrail modules into every harness.

    turn_snapshots  copy of the project before each turn, rewind          (features/turn_snapshots.py)
    honeytokens     decoy secrets that stop a session when touched        (features/honeytokens.py)
    kill_switch     kill a session's process tree; global halt            (features/kill_switch.py)
    taint           scrub hidden text; ask before exit actions after
                    untrusted content                                     (features/taint.py)
    test_guard      weakened-test detection, read-only harness files      (features/test_guard.py)
    unity_refs      Unity .meta / GUID reference firewall                 (features/unity_refs.py)

How each harness reaches them:

- Built-in loop: `install()` registers the hookbus handlers (pre_tool / post_tool / pre_complete / turn_end).
  When `[hooks] enabled = false` the bus does nothing, so `hookbus.run_pre_tool` / `run_post_tool` call
  `fallback_pre_tool` / `fallback_post_tool` here instead: the safety checks never depend on that switch.
- Claude Code and the Agent SDK: `pre_tool()` from their PreToolUse callbacks (before the tool advice and the
  approval gate), `tool_result()` for each result, `env()` for the child environment.
- Every harness (built-in, Agent SDK, Claude Code, Codex): `turn_start()` / `turn_end()` from
  agent/loop.py's `_run_turn`; Claude Code's self-woken turns call them from claude_code.py.
All of it is a no-op until `install()` ran (routes.register_routes does that), so a bare AppState in a test
behaves exactly as before.
"""
from __future__ import annotations

import asyncio
import fnmatch
import logging
import os
import re
import shlex
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from ..core.types import Message, TextBlock

if TYPE_CHECKING:
    from fastapi import APIRouter, FastAPI

    from ..app import AppState

log = logging.getLogger("gdw.guardrails")

KEY = "guardrails"
_LAST_SNAPSHOT: dict[str, str] = {}  # session id -> the snapshot taken when its current turn started
_END_SNAPSHOT: dict[str, str] = {}   # session id -> the snapshot taken when its last turn ended (next turn's baseline)
_CODEX_NOTED: set[str] = set()
CODEX_NOTICE = ("Codex runs its own tools; GameDevWorkstation's guardrails can only check them afterwards.")


class _Marker:
    """Stored in app.extensions so installation is idempotent (and shutdown's aclose scan skips it)."""


def installed(app: Any) -> bool:
    return KEY in getattr(app, "extensions", {})


def install(app: AppState) -> None:
    """Register the hookbus handlers of the guardrails (idempotent)."""
    if installed(app):
        return
    from . import held_out, honeytokens, kill_switch, taint, test_guard

    app.extensions[KEY] = _Marker()
    kill_switch.register_hooks(app)   # pre_tool order -200: the global halt
    honeytokens.register_hooks(app)   # pre_tool/post_tool order -100: decoy touched -> trip
    taint.register(app)               # pre_tool order 0: ask before exit actions after untrusted content
    test_guard.register_hooks(app)    # pre_tool 5 (harness files), pre_complete 20, turn_end 20
    held_out.register_hooks(app)      # pre_tool -50 (held-out tests unreadable), pre_complete 70 (run them)
    app.hooks.register("pre_tool", "guardrails.state", _state_hook, order=-150, fail="closed")  # data dir is off limits
    app.hooks.register("pre_tool", "guardrails.changes", _change_hook, order=3, fail="closed")  # config, deps, drift
    app.hooks.register("post_tool", "guardrails.journal", _journal_hook, order=50)  # writes outside the project
    sync_config(app)


def sync_config(app: Any) -> None:
    """Module-level switches that can't see the app (wrap_untrusted has no app argument)."""
    try:
        from ..agent import tools as agent_tools
        from . import taint

        agent_tools.SCRUB_UNTRUSTED = taint.scrub_enabled(app)
    except Exception:
        log.warning("guardrails: couldn't sync scrub switch", exc_info=True)


class _Review(BaseModel):
    paths: list[str] | None = None


def register(app_: FastAPI, api: APIRouter, S: AppState) -> None:
    """Feature routes of the guardrails (rewind, kill switch, trip-wire) plus the hookbus handlers."""
    from . import honeytokens, kill_switch, turn_snapshots

    install(S)
    turn_snapshots.register(app_, api, S)
    kill_switch.register(app_, api, S)
    honeytokens.register(app_, api, S)

    from fastapi import HTTPException

    from . import taint

    @api.get("/sessions/{sid}/tainted-writes")
    async def tainted_writes(sid: str) -> dict:
        if not S.store.get(sid):
            raise HTTPException(404)
        return {"paths": taint.tainted_writes(sid)}

    @api.post("/sessions/{sid}/tainted-writes/review")
    async def tainted_writes_review(sid: str, body: _Review | None = None) -> dict:
        if not S.store.get(sid):
            raise HTTPException(404)
        cleared = taint.clear_tainted_writes(sid, body.paths if body else None)
        return {"cleared": cleared, "paths": taint.tainted_writes(sid)}


# ------------------------------------------------------------------------------------------ notices


def notice(app: Any, sid: str, kind: str, text: str, **meta: Any) -> None:
    """A note under the chat (never sent to the model)."""
    try:
        app.store.add_message(sid, Message(role="assistant", content=[TextBlock(text=text)],
                                           meta={"notice": kind, **meta}))
    except Exception:
        log.warning("guardrails: notice not stored", exc_info=True)


def _folder(app: Any, sid: str) -> str | None:
    s = app.store.get(sid) or {}
    return s.get("folder") or None


# ------------------------------------------------------------------------------------------ turns


def implicit_baseline(app: Any, sid: str) -> str | None:
    """Synchronous, for a self-woken turn (no AgentRunner turn, tools may run before any async work finishes): the
    rewind point is the snapshot taken at the end of the last turn, which predates whatever wakes up now. Changes
    made between turns (a background job, your own edits) are then part of that turn's rewind range. None when
    there is no such snapshot (the turn start then takes one)."""
    snap = _END_SNAPSHOT.get(sid)
    if snap:
        _LAST_SNAPSHOT[sid] = snap
    return snap


async def turn_start(app: Any, sid: str, *, user_turn: bool = True, baseline: str | None = None) -> str | None:
    """Before any harness starts work on a turn. Returns why the turn must not start (the global halt, a
    tripped decoy), else None after: taint reset (user turns), the project snapshot (in a thread), the Unity
    reference scan (thread) and, outside the built-in loop, the test guard's baseline."""
    if not installed(app):
        return None
    from . import (
        honeytokens,
        kill_switch,
        taint,
        test_guard,
        turn_snapshots,
        unity_refs,
    )

    if why := kill_switch.turn_blocked(app, sid):
        return why
    s = app.store.get(sid)
    if not s:
        return None
    if user_turn:
        taint.reset_turn(app, sid)
    try:  # unapproved agent files in the project (.claude/, .mcp.json, CLAUDE.md ...) stay unloaded until approved
        from . import repo_trust

        await repo_trust.turn_start_review(app, s)
    except Exception:
        log.warning("guardrails: repo_trust review failed", exc_info=True)
    try:
        await asyncio.to_thread(honeytokens.ensure, app, sid)  # decoys exist before any process starts
    except Exception:
        log.warning("guardrails: honeytokens.ensure failed", exc_info=True)
    folder = s.get("folder")
    if s.get("harness") == "codex_cli" and sid not in _CODEX_NOTED:
        _CODEX_NOTED.add(sid)
        notice(app, sid, "codex_limits", CODEX_NOTICE, level="info")
    if baseline is None:
        _LAST_SNAPSHOT.pop(sid, None)
    if folder:
        if baseline is not None:  # self-woken turn: the end-of-turn snapshot already is the rewind point
            snap = baseline
        else:  # reuses the end-of-turn snapshot when nothing changed since; never raises
            snap = await turn_snapshots.on_turn_start(app, s, turn_id=str(int(time.time() * 1000)),
                                                      reuse=_END_SNAPSHOT.get(sid))
        if snap:
            _LAST_SNAPSHOT[sid] = snap
        try:
            await unity_refs.a_on_turn_start(app, s)
        except Exception:
            log.warning("guardrails: unity_refs start failed", exc_info=True)
        if s.get("harness", "builtin") != "builtin" and test_guard.enabled(app):
            try:  # the built-in loop's hooks begin it lazily; the other harnesses begin it here
                await asyncio.to_thread(test_guard.begin_turn, sid, folder)
            except Exception:
                log.warning("guardrails: test_guard begin failed", exc_info=True)
        try:  # after begin_turn: the turn's before-state for the test guard is the snapshot (git is the fallback)
            test_guard.set_turn_snapshot(sid, _LAST_SNAPSHOT.get(sid))
        except Exception:
            log.warning("guardrails: test_guard snapshot link failed", exc_info=True)
    return None


async def turn_end(app: Any, sid: str) -> None:
    """After any harness finished a turn (before the turn_end hooks run). Never raises."""
    if not installed(app):
        return
    from . import taint, test_guard, unity_refs

    try:
        for n in taint.drain_notices(app, sid):
            notice(app, sid, "taint", n)
        s = app.store.get(sid)
        if not s:
            return
        if s.get("folder"):
            await unity_refs.a_on_turn_end(app, s, _LAST_SNAPSHOT.get(sid))
            await _drift_turn_end(app, s, _LAST_SNAPSHOT.get(sid))
            from . import unity_autorun

            await unity_autorun.turn_end_review(app, s, _LAST_SNAPSHOT.get(sid))
            if not app.hooks.has("turn_end"):  # hooks off: the test guard's own turn_end handler won't run
                await test_guard.claude_code_turn_end(app, sid)
            if s.get("harness", "builtin") != "builtin":  # the built-in loop runs them at pre_complete
                await _held_out_turn_end(app, sid)
    except Exception:
        log.warning("guardrails: turn end failed for %s", sid, exc_info=True)
    finally:
        _LAST_SNAPSHOT.pop(sid, None)
    await _end_snapshot(app, sid)


async def _drift_turn_end(app: Any, s: dict, snap: str | None) -> None:
    from . import unity_drift

    try:
        found = await unity_drift.a_turn_end_findings(app, s, snap)
    except Exception:
        log.warning("guardrails: unity_drift turn end failed", exc_info=True)
        return
    if found:
        lines = [f"- {f.get('path')}: {f.get('detail')}" for f in found[:20]]
        notice(app, s["id"], "unity_drift", "Unity project drift after this turn:\n" + "\n".join(lines),
               level="warning", findings=found[:20])


async def _held_out_turn_end(app: Any, sid: str) -> None:
    """Claude Code / Codex have no pre_complete: run the held-out tests after the turn and report the result."""
    from . import held_out

    res = await held_out.run_on_complete(app, sid)
    if res.get("status") in ("fail", "error"):
        notice(app, sid, "held_out", held_out.block_text(res), level="warning", status=res["status"])
    elif res.get("status") == "pass":
        notice(app, sid, "held_out", "Held-out acceptance tests passed: " + str(res.get("summary") or ""), level="info",
               status="pass")


async def _end_snapshot(app: Any, sid: str) -> None:
    """The state a turn left behind: the baseline for whatever runs next (a self-woken turn, a background job's
    effects). Silent on failure here; the next turn start reports it."""
    try:
        from . import kill_switch, turn_snapshots

        s = app.store.get(sid)
        if not s or not s.get("folder") or kill_switch.turn_blocked(app, sid):
            return  # a refused turn changed nothing
        snap = await turn_snapshots.on_turn_start(app, s, "turn end", notify=False, kind="end")
        if snap:
            _END_SNAPSHOT[sid] = snap
        else:
            _END_SNAPSHOT.pop(sid, None)
    except Exception:
        log.warning("guardrails: end-of-turn snapshot failed for %s", sid, exc_info=True)


def snapshot_status(sid: str) -> dict:
    """How the latest snapshot of this session went (ok, snapshot id, reason when it failed)."""
    from . import turn_snapshots

    return turn_snapshots.status(sid)


def last_snapshot(sid: str) -> str | None:
    return _LAST_SNAPSHOT.get(sid)


# ------------------------------------------------------------------------------- tool calls (CC, SDK)

TRIP_REASON = "A decoy secret was touched; this session was stopped."


CHECK_FAILED = "GameDevWorkstation's safety checks failed on this tool call; it was not run."


async def pre_tool(app: Any, sid: str, name: str, inp: dict | None, *, cwd: Path | str | None = None,
                   policy: Callable[[str], str | None] | None = None, hookbus_tool: bool = False) -> str | None:
    """The safety checks below, failing closed: any unexpected error in them refuses the call (and is logged);
    only cancellation propagates."""
    try:
        return await _pre_tool(app, sid, name, inp, cwd=cwd, policy=policy, hookbus_tool=hookbus_tool)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - fail closed
        log.warning("guardrails: pre_tool failed for %s", name, exc_info=True)
        return CHECK_FAILED


async def _pre_tool(app: Any, sid: str, name: str, inp: dict | None, *, cwd: Path | str | None = None,
                    policy: Callable[[str], str | None] | None = None, hookbus_tool: bool = False) -> str | None:
    """The safety checks for one Claude Code / Agent SDK tool call, in order: kill switch and trip-wire,
    decoy touched, tool policy (so a refused tool never raises a card), taint gate, harness files. Returns the
    refusal text, or None to go on to the tool advice and the approval gate.
    hookbus_tool: GDW's own tool (mcp__gdw__*): the hook bus runs everything but the halt for it."""
    if not installed(app):
        return None
    from . import honeytokens, kill_switch, taint, test_guard

    inp = inp if isinstance(inp, dict) else {}
    if why := kill_switch.turn_blocked(app, sid):
        return why
    if hookbus_tool:
        return None
    if trip := honeytokens.check_tool_call(app, sid, name, inp):
        honeytokens.on_trip(app, sid, trip)
        return TRIP_REASON
    if why := state_refusal(name, inp, cwd=cwd, sid=sid):
        return why
    try:
        from . import held_out

        if why := held_out.pre_tool_reason(app, sid, name, inp, cwd):
            return why
    except Exception:  # noqa: BLE001 - fail closed
        log.warning("guardrails: held_out check failed", exc_info=True)
        return "GameDevWorkstation could not check this tool against the held-out tests."
    if policy is not None and (why := policy(name)):
        return why
    if why := await taint.check_and_confirm(app, sid, name, inp, cwd=cwd):
        return why
    try:
        from . import mcp_pins

        if why := mcp_pins.pre_tool_reason(app, sid, name):
            return why
    except Exception:  # noqa: BLE001 - fail closed
        log.warning("guardrails: mcp_pins check failed", exc_info=True)
        if name.startswith("mcp__"):
            return "GameDevWorkstation could not check this MCP tool against its approved definition."
    if why := await change_checks(app, sid, name, inp, cwd):
        return why
    folder = _folder(app, sid)
    if folder and test_guard.enabled(app):
        why = await asyncio.to_thread(test_guard.claude_code_pre_tool, app, sid, folder, name, inp)
        ask = None
        if why and test_guard.harness_mode(app) == "ask":
            ask, why = why, None  # harness_protect = "ask": a card instead of a refusal
        if why:
            return why
        if ask is None:
            try:  # an arbitrary-code tool (execute_code, execute_menu_item, ...) can reach harness files: ask
                ask = test_guard.harness_tool_ask_reason(app, folder, name, inp)
            except Exception:  # noqa: BLE001 - fail closed
                return "GameDevWorkstation could not check this tool against the protected test files."
        if ask:
            try:
                res = await app.approvals.ask(sid, "harness_edit", {"subject": name, "reason": ask})
            except Exception:  # noqa: BLE001 - fail closed
                return ask
            if not (isinstance(res, dict) and res.get("status") == "approved"):
                return f"User declined. {ask}"
    return None


# --------------------------------------------------------------- agent config written by an agent asks first

async def change_checks(app: Any, sid: str, name: str, inp: dict, cwd: Path | str | None) -> str | None:
    """Phase 2 checks shared by every harness (the hub's pre_tool and the built-in loop's hook): agent config
    written, new dependencies, Unity version / package drift. Each asks; returns the refusal text or None."""
    if why := _trash_bypass(app, sid, name, inp, cwd):  # deletes that skip the recoverable rm shim
        return why
    _journal_before(app, sid, name, inp, cwd)  # writes outside the project: keep the before-content
    if what := agent_config_write(name, inp, cwd):
        why = (f"This changes agent configuration ({what}): settings, hooks, MCP servers or instructions that "
               "Claude Code, Codex or GameDevWorkstation load for later turns.")
        try:
            res = await app.approvals.ask(sid, "agent_config", {"subject": name, "reason": why})
        except Exception:  # noqa: BLE001 - fail closed
            return why
        if not (isinstance(res, dict) and res.get("status") == "approved"):
            return f"User declined. {why}"
    try:
        from . import package_gate, unity_autorun, unity_drift

        if why := await unity_autorun.pre_tool_reason(app, sid, name, inp, cwd):  # Unity launched by shell, live-editor writes
            return why
        if why := await package_gate.gate(app, sid, name, inp, cwd):
            return why
        if why := await unity_drift.gate(app, sid, name, inp, cwd):
            return why
    except Exception:  # noqa: BLE001 - fail closed
        log.warning("guardrails: package/drift check failed", exc_info=True)
        return "GameDevWorkstation could not check this tool for new dependencies or Unity version changes."
    return None


def _roots(app: Any, sid: str | None, cwd: Path | str | None) -> list[str]:
    out = [str(x) for x in (_folder(app, sid) if sid else None, cwd) if x]
    if sid:
        try:
            out.append(str(app.worktrees_root(sid)))
        except Exception:  # noqa: BLE001
            pass
    return out


def _trash_bypass(app: Any, sid: str, name: str, inp: dict, cwd: Path | str | None) -> str | None:
    if not dict(getattr(app.config, "trash", None) or {}).get("enabled", True):
        return None
    from . import trash

    return trash.pre_tool_reason(name, inp, cwd, _roots(app, sid, cwd))


_WRITE_PATH_KEYS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path",
                    "write_file": "path", "edit_file": "path", "apply_patch": None}
_JOURNAL_PENDING: dict[tuple[str, str], bytes | None] = {}


def _write_target(name: str, inp: dict, cwd: Path | str | None) -> str | None:
    key = _WRITE_PATH_KEYS.get(name.rsplit("__", 1)[-1])
    raw = inp.get(key) if key else None
    if not isinstance(raw, str) or not raw:
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        if not cwd:
            return None
        p = Path(cwd) / p
    return os.path.realpath(p)


def _journal_before(app: Any, sid: str, name: str, inp: dict, cwd: Path | str | None) -> None:
    try:
        from . import trash

        path = _write_target(name, inp, cwd)
        if path and trash.is_outside(path, _roots(app, sid, cwd)):
            if len(_JOURNAL_PENDING) > 512:
                _JOURNAL_PENDING.clear()
            _JOURNAL_PENDING[(sid, path)] = trash.read_before(path)
    except Exception:  # noqa: BLE001 - the journal is a record, never a gate
        log.warning("guardrails: journal before-copy failed", exc_info=True)


def journal_after(app: Any, sid: str, name: str, inp: dict | None, cwd: Path | str | None) -> None:
    """After a write tool ran: log the write outside the project (hash before/after, before-copy for undo)."""
    try:
        from . import trash

        path = _write_target(name, inp if isinstance(inp, dict) else {}, cwd)
        if not path or (sid, path) not in _JOURNAL_PENDING:
            return
        before = _JOURNAL_PENDING.pop((sid, path))
        trash.record(sid, path, before, trash.read_before(path), name)
    except Exception:  # noqa: BLE001
        log.warning("guardrails: journal record failed", exc_info=True)


async def _journal_hook(ev: Any) -> Any:
    journal_after(ev.ctx.app, ev.session_id, ev.tool or "", ev.args if isinstance(ev.args, dict) else {},
                  getattr(ev.ctx, "folder", None))
    return None


async def _change_hook(ev: Any) -> Any:
    from .hookbus import HookResult

    why = await change_checks(ev.ctx.app, ev.session_id, ev.tool or "", ev.args if isinstance(ev.args, dict) else {},
                              getattr(ev.ctx, "folder", None))
    return HookResult("block", reason=why, gate="guardrails") if why else None


_CFG_NAME = re.compile(r"(?<![\w-])(\.claude(?:/|\b)|\.mcp\.json|claude(?:\.local)?\.md|agents(?:\.override)?\.md|gemini\.md|"
                       r"qwen\.md|opencode\.json|\.windsurfrules|\.clinerules|\.roomodes|copilot-instructions\.md|"
                       r"\.(?:cursor|windsurf|roo|agents|kiro|continue|opencode)/|\.vscode/mcp\.json|\.codex/|\.gemini/|"

                       r"\.husky/|\.githooks/|\.vscode/(?:tasks|settings|launch)\.json|\.pre-commit-config\.ya?ml|"
                       r"\.cargo/config(?:\.toml)?\b|\.yarnrc\.yml|\.devcontainer/|\.envrc\b|"
                       r"\.cursorrules|\.claude\.json|\.gamedevworkstation/(?:hooks|held_out)\.toml)", re.IGNORECASE)
_PLAN_FILE = re.compile(r"/\.claude/plans/[^/]+\.md$")
_READ_TOOLS = {"read", "glob", "grep", "ls", "read_file", "list_dir", "search", "search_files", "notebookread", "view"}
# names a shell glob could be spelling (matched with fnmatch; a leading dot must be written, as in a shell)
_CFG_NAMES = (".claude", ".codex", ".gemini", ".mcp.json", ".cursorrules", ".claude.json", "claude.md", "claude.local.md",
              "agents.md", "agents.override.md", "gemini.md", "qwen.md", "opencode.json", ".windsurfrules", ".clinerules",
              ".roomodes", ".cursor", ".windsurf", ".roo", ".agents", ".kiro", ".continue", ".opencode")
# in-project files the user's own tools run later (git hooks, IDE tasks, cargo/yarn config, direnv): same ask
_RUNS_LATER_NAMES = (".husky", ".githooks", ".pre-commit-config.yaml", ".pre-commit-config.yml", ".cargo", ".yarnrc.yml",
                     ".devcontainer", ".envrc")
_CFG_DIRS = {".claude", ".codex", ".gemini"}
_SHELL_READ_CMDS = {"cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "ls", "wc", "file", "stat", "diff",
                    "bat", "nl", "echo", "printf", "pwd", "test", "[", "tree", "du", "realpath", "readlink", "cmp", "od",
                    "xxd", "strings", "which", "type", "true", "false", "cd", "pushd", "popd", "export", "set", "unset",
                    "alias", "read", "sleep", "date", "env", "wait", "source", ".", "open", "code", "md5", "md5sum",
                    "shasum", "sha256sum", "basename", "dirname", "sort", "uniq", "cut", "tr", "jq"}
_GIT_READ = {"status", "diff", "log", "show", "blame", "grep", "ls-files", "ls-tree", "check-ignore", "rev-parse", "branch",
             "tag", "remote", "config", "describe", "shortlog", "reflog", "fetch", "add", "commit", "cat-file", "help",
             "version", "stash", "worktree", "clone", "init", "lfs"}
_GIT_MERGE = {"pull", "merge", "rebase", "cherry-pick", "revert"}
_WRITE_ALL = {"mv", "rm", "unlink", "shred", "truncate", "touch", "chmod", "chown", "chflags", "xattr", "rmdir", "mkdir",
              "sed", "perl", "ruby", "gsed", "ed", "ex", "vi", "vim", "nano", "emacs", "awk", "gawk", "git-rm", "chgrp"}
_WRITE_LAST = {"cp", "ln", "install", "rsync", "scp", "ditto", "tar", "unzip", "zip", "curl", "wget", "tee", "dd"}
_WRAPPERS = {"sudo", "env", "command", "nohup", "time", "exec", "nice", "builtin", "doas", "caffeinate", "stdbuf"}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_WILD = frozenset("*?[]!")


def _has_agent_files(cwd: Path | str | None) -> bool:
    if not cwd:
        return True  # can't tell: assume it has
    try:
        d = Path(cwd)
        return any((d / n).exists() for n in (*_CFG_NAMES, "CLAUDE.md", "AGENTS.md", "GEMINI.md"))
    except OSError:
        return True


def _cfg_word(word: str, cwd: Path | str | None = None) -> str | None:
    """Does this (already unquoted) shell word name, or could a glob/brace in it name, an agent-config file?"""
    for w in _braces(word):
        w = w.replace("\\", "/")
        if m := _CFG_NAME.search(w):
            return m.group(1)
        if not _WILD & set(w):
            continue
        for comp in w.split("/"):
            c = comp.casefold()
            if not (_WILD & set(c)) or set(c) <= _WILD:
                continue
            for n in (*_CFG_NAMES, *_RUNS_LATER_NAMES):
                if fnmatch.fnmatchcase(n, c) and (not n.startswith(".") or c.startswith(".")):
                    return n
        if cwd:  # a pattern with no letters of its own (`*`, `??`): what does it match on disk
            try:
                import glob as _glob

                for hit in _glob.glob(w, root_dir=str(cwd))[:400]:
                    if any(part.casefold() in _CFG_NAMES for part in hit.replace("\\", "/").split("/")):
                        return hit
            except (OSError, ValueError):
                return w
    return None


def _split_command(x: str) -> list[list[str]] | None:
    """The command as simple commands (lists of words, quotes and escapes removed the way a shell joins them;
    redirections kept as their own words). None when it can't be tokenized."""
    try:
        lex = shlex.shlex(x, posix=True, punctuation_chars=";&|<>()\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        lex.commenters = ""
        toks = list(lex)
    except ValueError:
        return None
    cmds: list[list[str]] = [[]]
    for t in toks:
        if t and set(t) <= set(";&|\n()") and not (t.startswith("&") and t != "&" and ">" in t):
            cmds.append([])
        else:
            cmds[-1].append(t)
    return [c for c in cmds if c]


def _is_redirect(t: str) -> bool:
    return bool(t) and set(t) <= set("<>&|") and ("<" in t or ">" in t)


def _patch_names(path: str, cwd: Path | str | None) -> str | None:
    """The agent-config file a patch file's headers name, '?' if it can't be read (so: ask), or None."""
    try:
        base = Path(cwd) if cwd else Path.cwd()
        f = (base / path).resolve()
        if base.resolve() not in (f, *f.parents) or not f.is_file() or f.stat().st_size > 8_000_000:
            return "a patch file that can't be checked"
        text = f.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "a patch file that can't be read"
    for ln in text.splitlines():
        if re.match(r"(?:diff |\+\+\+ |--- |rename (?:to|from) |copy (?:to|from) |\*\*\* )", ln) and (m := _CFG_NAME.search(ln.replace("\\", "/"))):
            return m.group(1)
    return None


# git settings that make the user's own git (outside the sandbox) run a program later (red team rt07 F6)
_GIT_RUNS_CFG = (r"^(?:core\.(?:hookspath|fsmonitor|sshcommand|pager|editor|askpass|gitproxy)|alias\.|credential\.|"
                 r"filter\.|diff\.[^.]+\.(?:command|textconv)|merge\.[^.]+\.driver|sequence\.editor|gpg\.program|"
                 r"include\.path|includeif\.|merge\.tool|mergetool\.|difftool\.|diff\.tool|core\.(?:worktree|excludesfile|attributesfile)|"
                 r"url\..*\.(?:push)?insteadof|remote\..*\.(?:pushurl|receivepack|uploadpack|vcs)|submodule\..*\.update|"
                 r"trailer\..*\.command|uploadpack\.packobjectshook|core\.(?:hooksdir))")


def _simple_write(cmd: list[str], cwd: Path | str | None, in_cfg: bool, depth: int) -> tuple[str | None, bool]:
    """(the agent-config file this simple command writes or None, whether it left us inside an agent-config folder)."""
    words: list[str] = []
    targets: list[str] = []  # redirection targets and what they read from
    reads_from: list[str] = []
    i = 0
    while i < len(cmd):
        t = cmd[i]
        if _is_redirect(t) and i + 1 < len(cmd):
            (targets if ">" in t else reads_from).append(cmd[i + 1])
            i += 2
            continue
        if _is_redirect(t):
            i += 1
            continue
        m = re.match(r"^(\d*)(>>?|&>>?|>\|)(.+)$", t)  # glued: >file, 2>file
        if m and not t.startswith("-"):
            targets.append(m.group(3))
        else:
            words.append(t)
        i += 1
    while words and (re.match(r"^[A-Za-z_]\w*=", words[0]) or words[0] in _WRAPPERS):
        words = words[1:]
    # write targets: a name or glob for one counts; a target computed by a substitution can't be checked
    for tg in targets:
        if hit := _cfg_word(tg, cwd):
            return hit, in_cfg
        if "$" in tg or "`" in tg:  # $f, ${f}.json, $'\x2emcp.json', $(...)
            return "a file name computed by the shell", in_cfg
        if in_cfg and not tg.startswith("/dev/"):
            return "a file in an agent-config folder", in_cfg
    if not words:
        return None, in_cfg
    prog, args = os.path.basename(words[0]).casefold(), words[1:]
    named = lambda ws: next((h for w in ws if (h := _cfg_word(w, cwd))), None)  # noqa: E731
    plain = [a for a in args if not (a.startswith("-") and len(a) > 1)]
    if prog in ("cd", "pushd"):
        if plain and ("$" in plain[0] or "`" in plain[0]):
            return None, True  # cd $d: can't tell where later writes land; treat it like an agent-config folder
        return None, bool(plain and any(_CFG_NAME.search(w.replace("\\", "/") + "/") or _cfg_word(w, cwd) for w in plain[:1]))
    # output-file options (sort -o, --output=, wget -P / --directory-prefix): their values are write targets
    outs = [args[j + 1] for j, a in enumerate(args) if a in ("-o", "--output", "-P", "--directory-prefix", "-O",
                                                               "--output-document") and j + 1 < len(args)]
    outs += [a.split("=", 1)[1] for a in args if a.startswith(("--output=", "--directory-prefix=", "--output-document="))]
    outs += [a[2:] for a in args if re.match(r"^-[oPO]\S", a)]
    for o in outs:
        if hit := _cfg_word(o, cwd) or (_CFG_NAME.search(o.replace("\\", "/") + "/") and o):
            return (hit if isinstance(hit, str) else o), in_cfg
        if "$" in o or "`" in o:
            return "a file name computed by the shell", in_cfg
    if prog in _SHELLS | {"eval"} and depth < 3:
        for j, a in enumerate(args):
            if a == "-c" or (a.startswith("-") and not a.startswith("--") and a.endswith("c")):
                return (_command_write(args[j + 1], cwd, depth + 1) if j + 1 < len(args) else None), in_cfg
        if prog == "eval":
            return _command_write(" ".join(args), cwd, depth + 1), in_cfg
    if prog == "find" and not {"-exec", "-execdir", "-ok", "-delete", "-fprint", "-fprintf"} & set(args):
        return None, in_cfg
    if prog == "xargs" and plain:
        return _simple_write(plain, cwd, in_cfg, depth)[0] or named(args), in_cfg
    if prog == "git":
        sub = next((a for a in plain), "")
        rest = plain[1:]
        if sub in ("apply", "am"):
            if {"--check", "--stat", "--numstat", "--summary"} & set(args):
                return None, in_cfg
            files = [a for a in rest] + reads_from
            if not files or "-" in files:
                return "a patch read from stdin", in_cfg
            return next((h for f in files if (h := _patch_names(f, cwd))), None), in_cfg
        if sub == "config" and any(a in ("-f", "--file") or a.startswith("--file=") or (a.startswith("-f") and len(a) > 2
                                                                               and not a.startswith("--"))
                                   for a in args):
            return "git config -f (it writes a config file git runs later)", in_cfg
        if sub == "config" and any(re.match(_GIT_RUNS_CFG, a, re.I) for a in rest):
            return "git config that runs commands later (hooksPath, fsmonitor, aliases, filters ...)", in_cfg
        if sub == "init" and any(a.startswith("--template") for a in args):
            return "git init --template (it copies hooks)", in_cfg
        if sub == "submodule" and rest[:1] == ["add"]:
            return "a git submodule (it pulls in a foreign tree with its own agent files)", in_cfg
        if sub in _GIT_MERGE or (sub == "stash" and rest[:1] in (["pop"], ["apply"])):
            return (f"git {sub} (it can bring in agent-config files)" if _has_agent_files(cwd) else None), in_cfg
        if sub in ("checkout", "restore", "reset", "switch") or sub in ("rm", "mv", "clean"):
            if hit := named(rest):
                return hit, in_cfg
            if sub in ("checkout", "restore") and ("." in rest) and _has_agent_files(cwd):
                return f"git {sub} . (it can restore agent-config files)", in_cfg
            return None, in_cfg
        if sub in _GIT_READ or not sub:
            return None, in_cfg
        return named(args), in_cfg
    if prog == "patch":
        inputs = [args[j + 1] for j, a in enumerate(args) if a in ("-i", "--input") and j + 1 < len(args)]
        files = inputs + reads_from
        if "--dry-run" in args:
            return None, in_cfg
        if not files:
            return named(args) or "a patch read from stdin", in_cfg
        return named(args) or next((h for f in files if (h := _patch_names(f, cwd))), None), in_cfg
    if prog in _SHELL_READ_CMDS or prog in ("pwd", "open"):
        return None, in_cfg
    if prog == "dd":
        return next((h for a in args if a.startswith("of=") and (h := _cfg_word(a[3:], cwd))), None), in_cfg
    if prog == "tee":
        return named(plain), in_cfg
    if prog in _WRITE_LAST - {"tee", "dd"}:
        dest = [plain[-1]] if plain else []
        dest += [args[j + 1] for j, a in enumerate(args) if a in ("-t", "--target-directory") and j + 1 < len(args)]
        dest += [a.split("=", 1)[1] for a in args if a.startswith("--target-directory=")]
        if prog in ("tar", "unzip", "zip", "curl", "wget"):
            dest = args  # extract/-o/-d targets can be anywhere in the arguments
        return named(dest), in_cfg
    if prog in _WRITE_ALL:
        return named(args), in_cfg
    return named(args), in_cfg  # an unknown program or an interpreter naming the file: conservative


_GIT_CFG_PATH = re.compile(r"(?<![\w-])\.git/(?:hooks(?:/|\b)|config\b|info/|[^/\s]*[*?\[])", re.IGNORECASE)
_GIT_CFG_WRITE = re.compile(r">|\b(?:tee|cp|mv|ln|install|dd|rsync|ditto|touch|chmod|truncate|patch|unzip|tar)\b|"
                            r"\bsed\s+(?:-\w*\s+)*-i|\s-o\s|--output")


def _command_write(x: str, cwd: Path | str | None = None, depth: int = 0) -> str | None:
    """The agent-config file a shell command line would write, or None. A plain read of one never counts; only the
    real write targets (redirections, tee/cp/mv/ln/install/rsync/dd destinations, sed -i files, ...) count, and
    interpreters or unknown programs that name one are treated as writing it."""
    code = []  # heredoc bodies: data for a redirect or cat, code when fed to a shell or interpreter

    def _doc(m: re.Match) -> str:
        if _INTERP.match(os.path.basename(m.group(1).split()[0] if m.group(1).split() else "")) or re.search(
                r"\b(?:sh|bash|zsh|python[\d.]*|node|ruby|perl)\b", m.group(1)):
            code.append(m.group(3))
        return m.group(1) + "\n"
    x = re.sub(r"(?ms)^([^\n]*?<<-?\s*['\"]?(\w+)['\"]?[^\n]*)\n(.*?)(?:^[ \t]*\2[ \t]*$|\Z)", _doc, x)
    if any(_CFG_NAME.search(c) for c in code):
        return _CFG_NAME.search("\n".join(code)).group(1)
    if _GIT_CFG_PATH.search(re.sub(r"/(?:\.?/)+", "/", x.replace("\\", "/")).replace("'", "").replace('"', "")) \
            and _GIT_CFG_WRITE.search(x):
        return ".git hooks or config (your own git runs them later)"  # the file tools refuse .git outright
    cmds = _split_command(x)
    if cmds is None:  # unbalanced quotes etc.: look at the text with the quote characters removed, any name counts
        m = _CFG_NAME.search(re.sub(r"['\"]", "", x).replace("\\", "/"))
        return m.group(1) if m else None
    in_cfg = False
    for c in cmds:
        hit, in_cfg = _simple_write(c, cwd, in_cfg, depth)
        if hit:
            return hit
    return None


def agent_config_write(name: str, inp: dict, cwd: Path | str | None = None) -> str | None:
    """The agent-config file a tool call would write (project or anywhere), or None. Reads never count. A shell
    command is normalised first (quotes and escapes removed as a shell joins words, braces expanded, words that are
    globs matched against the config names) and only its write targets count; see _command_write."""
    base = name.rsplit("__", 1)[-1].lower()
    if base in _READ_TOOLS:
        return None
    for k, v in inp.items():
        vals = v if isinstance(v, list) else [v]
        for x in vals:
            if not isinstance(x, str):
                continue
            kl = k.lower()
            if kl in PATH_KEYS and (m := _CFG_NAME.search(x.replace("\\", "/"))):
                if _PLAN_FILE.search(x.replace("\\", "/")):
                    continue  # Claude Code's own plan file (Plan mode), not configuration
                return m.group(1)
            if kl in COMMAND_KEYS and (hit := _command_write(x, cwd)):
                return hit
            if kl in ("patch", "input", "diff") and (m := re.search(
                    r"^(?:\*\*\* (?:Add|Update|Delete) File:|\+\+\+ |--- ).*?" + _CFG_NAME.pattern, x,
                    re.IGNORECASE | re.MULTILINE)):
                return m.group(1)
    return None


# ------------------------------------------------------------------ the guardrails' own state is off limits

STATE_REFUSAL = ("That is GameDevWorkstation's own data folder (snapshots, decoys, the kill switch, settings); "
                 "agents may not read or change it.")
# subfolders of the data dir any session may use: full command output, media, caches ...
_FREE = {"tool_outputs", "jobs", "media", "cache", "appearance", "logs"}
# per-session folders (claude_code/<sid>/work|helper, worktrees/<sid>, sessions/<sid>*): only the owning session
# skills/ is readable by everyone and writable by nobody (user skills override built-ins in every session's prompt)
_TOP_NAMES = ("config.toml", "gamedevworkstation.db", "gamedevworkstation.db-wal", "gamedevworkstation.db-shm",
              "kill_switch.json", "honeytokens", "turn-snapshots", "claude_code", "worktrees", "sessions", "skills",
              "tool_outputs", "jobs", "media", "cache", "appearance", "logs", "tool_policy.toml")
# agent config that GDW or the CLI loads: never writable (or readable) from inside an agent's own folders
_AGENT_CFG = {".claude", ".mcp.json", "claude.md", "claude.local.md", ".claude.json", "settings.json",
              "settings.local.json", "agents.md", "agents.override.md", ".codex", ".cursorrules"}
_GIT_PROTECTED = {"hooks", "config", "info", "modules"}
PATH_KEYS = {"file_path", "path", "paths", "notebook_path", "file", "files", "filename", "filepath", "directory", "dir",
             "folder", "cwd", "target", "destination", "dest", "source", "src", "dst", "old_path", "new_path",
             "from", "to", "glob", "include"}  # + "pattern" for the Glob tool
COMMAND_KEYS = {"command", "cmd", "script", "shell_command", "commands", "code"}
_TEXT_KEYS = {"content", "new_string", "old_string", "text", "pattern", "query", "regex", "message", "prompt", "body"}
_UNIQUE_STATE = re.compile(r"(?<![\w.])turn-snapshots(?=/|['\"\s*;|&)]|$)|kill_switch\.json|tripped\.json|(?<![\w.])honeytokens/|/honeytokens(?![\w.])"
                           r"|\$\{?GDW_HOME\}?|%GDW_HOME%", re.IGNORECASE)
_CASE = sys.platform in ("darwin", "win32")
_READ_CMDS = {"cat", "ls", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "find", "wc", "file", "stat",
              "tree", "diff", "cmp", "du", "bat", "nl", "od", "xxd", "strings", "realpath", "readlink", "pwd", "echo",
              "test", "[", "cd", "pushd"}
_INTERP = re.compile(r"^(python[\d.]*|pypy\d*|node|nodejs|ruby|perl|php|osascript|deno|bun|sh|bash|zsh|dash|ksh|fish|awk|"
                     r"gawk|lua|pwsh|powershell|swift|tclsh|expect)$")


def _fold(x: str) -> str:
    return x.casefold() if _CASE else x


def _data_dir() -> Path | None:
    try:
        from ..config import data_dir

        return data_dir().resolve()
    except Exception:  # noqa: BLE001
        return None


def _agent_config(parts: tuple[str, ...], write: bool) -> bool:
    low = [p.casefold() for p in parts]
    for i, p in enumerate(low):
        if p in _AGENT_CFG:
            return True
        if p == ".git":
            nxt = low[i + 1] if i + 1 < len(low) else None
            if nxt in _GIT_PROTECTED or (nxt is None and write):
                return True
    return False


def _allowed_under(rel_parts: tuple[str, ...], sid: str | None = None, write: bool = True) -> bool:
    """May this path below the data dir be used by session `sid`? (parts are case-folded like sid)."""
    if not rel_parts:
        return False
    top, s = rel_parts[0], (_fold(sid) if sid else None)
    if top in _FREE:
        return True
    if top == "skills":
        return not write
    if not s:
        return False
    if top == "claude_code":
        return (len(rel_parts) >= 3 and rel_parts[1] == s and rel_parts[2] in ("work", "helper")
                and not _agent_config(rel_parts[3:], write))
    if top == "worktrees":
        return len(rel_parts) >= 2 and rel_parts[1] == s and not _agent_config(rel_parts[2:], write)
    if top == "sessions":
        return (len(rel_parts) >= 2 and (rel_parts[1] == s or rel_parts[1].startswith(s + "."))
                and not _agent_config(rel_parts[2:], write))
    return False


def _in_state(p: str, dd: Path, sid: str | None, write: bool) -> bool:
    """True when this absolute path (lexically, or after following symlinks) is protected state."""
    b = _fold(str(dd))
    for cand in {os.path.normpath(p), os.path.realpath(p)}:
        a = _fold(cand)
        if a == b or a.startswith(b + os.sep):
            parts = tuple(x for x in a[len(b):].split(os.sep) if x)
            if not _allowed_under(parts, sid, write):
                return True
    return False


def _braces(v: str) -> list[str]:
    m = re.search(r"\{([^{}]*,[^{}]*)\}", v)
    if not m or len(v) > 300:
        return [v]
    out: list[str] = []
    for alt in m.group(1).split(","):
        out += _braces(v[:m.start()] + alt + v[m.end():])
        if len(out) > 64:
            break
    return out


def _glob_reaches(pat: str, dd: Path, sid: str | None, write: bool) -> bool:
    """Can this absolute glob pattern match the data dir itself or something protected below it?"""
    segs = [s for s in _fold(pat).split("/") if s]
    dparts = [x for x in _fold(str(dd)).split("/") if x]

    def rec(i: int, j: int):
        if j == len(dparts):
            yield segs[i:]
            return
        if i == len(segs):
            return
        s = segs[i]
        if s == "**":
            yield from rec(i + 1, j)
            yield from rec(i, j + 1)
        elif fnmatch.fnmatchcase(dparts[j], s):
            yield from rec(i + 1, j + 1)

    for r in rec(0, 0):
        if not r:
            return True
        first = r[0]
        if first == "**" or re.search(r"[*?\[]", first):
            if any((first == "**" or fnmatch.fnmatchcase(n, first)) and n not in _FREE for n in _TOP_NAMES):
                return True
            continue
        lit: list[str] = []
        for s in r:
            if re.search(r"[*?\[]", s):
                break
            lit.append(s)
        if not _allowed_under(tuple(lit), sid, write):
            return True
    return False


def _hits(value: str, cwds: list, dd: Path, sid: str | None, write: bool) -> bool:
    """True when this path word (~, $HOME, quotes already removed; relative to any of `cwds`; with .., a symlink, a
    brace or a glob) is protected state."""
    home = str(Path.home())
    v = value.replace("${HOME}", home).replace("$HOME", home)
    if v == "~" or v.startswith("~/"):
        v = home + v[1:]
    if not v or "\0" in v or "$" in v or "`" in v or len(v) > 2000:
        return False
    for c in (cwds or [None]):
        for w in _braces(v):
            p = w if os.path.isabs(w) else os.path.join(str(c or "."), w)
            p = re.sub(r"^/{2,}", "/", os.path.abspath(p))
            if re.search(r"[*?\[]", p):
                segs = p.split("/")  # follow symlinks in the literal leading part (/var -> /private/var)
                k = next((n for n, x in enumerate(segs) if re.search(r"[*?\[]", x)), len(segs))
                real_p = "/".join([os.path.realpath("/".join(segs[:k]) or "/")] + segs[k:])
                if any(_glob_reaches(os.path.normpath(q), dd, sid, write) for q in {p, real_p}):
                    return True
                try:
                    import glob as _glob

                    for m in _glob.glob(p)[:200]:
                        if _in_state(m, dd, sid, write):
                            return True
                except (OSError, ValueError):
                    return True
            elif _in_state(p, dd, sid, write):
                return True
    return False


def _path_refusal(value: str, cwd: Path | str | None, dd: Path, sid: str | None = None, write: bool = True,
                  cwds: list | None = None) -> bool:
    return _hits(value, cwds if cwds is not None else [str(cwd) if cwd else None], dd, sid, write)


def _hints(dd: Path) -> list[str]:
    hs = {"gamedevworkstation", "config.toml", "tool_policy", "gamedevworkstation.db", "application support/game"}
    for n in (dd.name, dd.parent.name):
        if len(n) >= 8:
            hs.add(n)
    return [_fold(h) for h in hs]


def _command_refusal(cmd: str, dd: Path, cwd: Path | str | None = None, sid: str | None = None) -> bool:
    """True when a shell command touches the data dir. Tracks the effective cwd across `cd`/`pushd`, resolves every
    word as a path (~, $HOME, $PWD, quotes, .., symlinks, braces, globs matched against the data dir) and fails
    closed on what it cannot resolve ($VAR, $(..), backticks, code run by an interpreter) when the command also
    names a data-dir component. A use of an allowed subfolder (tool_outputs/, own worktree ...) is fine."""
    home = str(Path.home())
    if _UNIQUE_STATE.search(cmd):
        return True
    unresolved = bool(re.search(r"\$\(|`|\$\{?(?!(?:HOME|PWD)\b)\w", cmd))
    text = cmd.replace("\r", "\n").replace("\n", " ; ")
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        toks = list(lex)
    except ValueError:
        toks = text.replace("\\", "").replace("'", "").replace('"', "").split()
        unresolved = True
    segs: list[list[str]] = [[]]
    for t in toks:
        if re.fullmatch(r"[();|&]+", t):
            segs.append([])
        else:
            segs[-1].append(t)
    cwds: list = [os.path.abspath(str(cwd))] if cwd else [None]
    cmd_write = False
    interp = False
    for seg in segs:
        words = [t for t in seg if not re.fullmatch(r"[0-9]*[<>&]+[0-9]*", t)]
        i = 0
        while i < len(words) and re.match(r"^[A-Za-z_]\w*=", words[i]):
            i += 1
        w0 = os.path.basename(words[i]) if i < len(words) else ""
        redirect_out = any(">" in t and set(t) <= set("0123456789<>&") for t in seg)
        ro = (w0 in _READ_CMDS and not redirect_out
              and not any(t in ("-delete", "-exec", "-execdir", "-ok", "-fprint", "-fls", "-o", "--output") for t in words))
        cmd_write = cmd_write or not ro
        if any(_INTERP.match(os.path.basename(t)) for t in words[: i + 4]):
            interp = True
        for t in words:
            for piece in {t, t.split("=", 1)[1] if "=" in t else t}:
                if _hits(piece, cwds, dd, sid, not ro):
                    return True
            if re.search(r"[\s()'\";]", t):  # code or a message: look at every word in it
                for piece in re.split(r"""[\s'"`(),;=]+""", t):
                    if piece and _hits(piece, cwds, dd, sid, not ro):
                        return True
        if w0 in ("cd", "pushd", "popd", "chdir"):
            args = [t for t in words[i + 1:] if not t.startswith("-")]
            arg = args[0] if args else "~"
            if w0 == "popd" or arg == "-" or "$" in arg.replace("$HOME", "").replace("${HOME}", "").replace("$PWD", "") or "`" in arg:
                unresolved = True
                continue
            a = arg.replace("${HOME}", home).replace("$HOME", home)
            if a == "~" or a.startswith("~/"):
                a = home + a[1:]
            new: list = []
            for c in cwds:
                p = a if os.path.isabs(a) else os.path.join(str(c or "."), a)
                if re.search(r"[*?\[{]", p):
                    import glob as _glob

                    for w in _braces(p):
                        new += [m for m in _glob.glob(w)[:50] if os.path.isdir(m)]
                    continue
                p = re.sub(r"^/{2,}", "/", os.path.abspath(p))
                new += [os.path.normpath(p), os.path.realpath(p)]
            cwds = list(dict.fromkeys(new)) or cwds
    base = _fold(str(dd))
    ftext = _fold(re.sub(r"/{2,}", "/", " ".join(toks).replace("${HOME}", home).replace("$HOME", home)))
    ftext = re.sub(r"(?<![\w~$])~(?=/|\s|$|\*)", _fold(home), ftext)
    forms = {base, _fold("/".join(dd.parts[-2:]))}  # Application Support/GameDevWorkstation
    try:
        forms.add(_fold(str(dd.relative_to(Path(home).resolve()))))
    except ValueError:
        pass
    for f in forms:
        for m in re.finditer(re.escape(f), ftext):
            end = m.end()
            if end < len(ftext) and (ftext[end].isalnum() or ftext[end] in "_-."):
                continue  # a longer name (GameDevWorkstationX)
            rest = tuple(x for x in ftext[end:].split()[0].split("/") if x) if ftext[end:end + 1] == "/" else ()
            if _allowed_under(rest, sid, cmd_write):
                continue
            return True
    low = _fold(cmd)
    if (unresolved or interp) and any(h in low for h in _hints(dd)):
        return True
    if interp and re.search(r"GDW_HOME(?!\s*=)", cmd, re.IGNORECASE):
        return True
    return False


_READ_TOOL = re.compile(r"^(read|get|list|ls|view|search|glob|grep|find|stat|open|cat|tree|notebookread)", re.IGNORECASE)


def state_refusal(name: str, inp: dict | None, *, cwd: Path | str | None = None, sid: str | None = None) -> str | None:
    """Refuse a tool call that targets GameDevWorkstation's own state (snapshots, decoys, tripped.json,
    kill_switch.json, config.toml, the database ...): file tools by path (and Glob patterns), shell commands by every
    path they resolve to (see _command_refusal). Per-session folders are usable by that session only (`sid`), never
    their agent config (.claude, CLAUDE.md, .mcp.json, settings, .git/hooks); skills/ is read-only. Fails closed.
    GDW's own internal tools (mcp__gdw__*) are exempt."""
    if not isinstance(inp, dict) or name.startswith("mcp__gdw__"):
        return None
    dd = _data_dir()
    if dd is None:
        return None
    try:
        low = name.lower()
        glob_tool = low in ("glob", "globtool")
        write = not _READ_TOOL.match(low.rsplit("__", 1)[-1])
        base = inp.get("path") if isinstance(inp.get("path"), str) else None
        cwd0 = os.path.abspath(str(cwd)) if cwd else None
        cwds = [cwd0]
        if base and (glob_tool or low in ("grep", "greptool")):  # patterns are relative to `path`
            b = os.path.expanduser(base)
            b = b if os.path.isabs(b) else os.path.join(cwd0 or ".", b)
            cwds = list(dict.fromkeys([os.path.normpath(b), os.path.realpath(b)]))

        def walk(v: Any, key: str = "") -> bool:
            if isinstance(v, dict):
                return any(walk(x, str(k).lower()) for k, x in v.items())
            if isinstance(v, (list, tuple)):
                return any(walk(x, key) for x in v)
            if not isinstance(v, str):
                return False
            if key in COMMAND_KEYS:
                return _command_refusal(v, dd, cwd0, sid)
            if key in ("pattern", "glob", "include") and (glob_tool or key != "pattern"):
                return _hits(v, cwds, dd, sid, write) or bool(_UNIQUE_STATE.search(v))
            if key in PATH_KEYS:
                return _hits(v, [cwd0], dd, sid, write) or bool(_UNIQUE_STATE.search(v))
            if key not in _TEXT_KEYS and len(v) < 1024 and "\n" not in v and (
                    v.startswith(("/", "~", "file://", "$HOME", "${HOME}")) or "../" in v):
                return _hits(v[7:] if v.startswith("file://") else v, [cwd0], dd, sid, write)
            return False

        return STATE_REFUSAL if walk(inp) else None
    except Exception:
        log.warning("guardrails: state check failed", exc_info=True)
        return STATE_REFUSAL


def _state_hook(ev: Any) -> Any:
    """Built-in loop (hook bus): the same refusal."""
    from .hookbus import HookResult

    sess = getattr(ev.ctx, "session", None)
    sid = sess.get("id") if isinstance(sess, dict) else None
    why = state_refusal(ev.tool or "", ev.args if isinstance(ev.args, dict) else {}, cwd=getattr(ev.ctx, "folder", None), sid=sid)
    return HookResult("block", reason=why, gate="guardrails") if why else None


def tool_result(app: Any, sid: str, name: str, inp: dict | None, text: str | None, *,
                cwd: Path | str | None = None) -> None:
    """A tool result arrived from Claude Code / the Agent SDK: a decoy in it trips the wire, outside content
    taints the turn (hidden text becomes a notice at the end of the turn). GDW can't rewrite these results."""
    if not installed(app):
        return
    from . import honeytokens, taint

    try:
        if trip := honeytokens.check_tool_output(app, sid, name, text or ""):
            honeytokens.on_trip(app, sid, trip)
        taint.mark_from_result(app, sid, name, inp if isinstance(inp, dict) else {}, text or "", cwd=cwd)
    except Exception:
        log.warning("guardrails: tool result check failed", exc_info=True)
    journal_after(app, sid, name, inp, cwd)


def observed_call(app: Any, sid: str, name: str, inp: dict | None, text: str | None, *,
                  cwd: Path | str | None = None) -> None:
    """A tool call Codex already ran (its events only report completed items): a decoy in the input or the output
    trips the wire (the kill takes Codex's process tree with it), outside content taints the turn."""
    if not installed(app):
        return
    from . import honeytokens

    try:
        if trip := honeytokens.check_tool_call(app, sid, name, inp if isinstance(inp, dict) else {}):
            honeytokens.on_trip(app, sid, trip)
    except Exception:
        log.warning("guardrails: observed call check failed", exc_info=True)
    tool_result(app, sid, name, inp, text, cwd=cwd)


# ------------------------------------------------------------------------ hook bus fallback ([hooks] off)


async def fallback_pre_tool(app: Any, ctx: Any, name: str, args: dict) -> Any:
    """run_pre_tool with `[hooks] enabled = false`: the same safety checks as the registered handlers
    (halt, decoys, taint), as a HookResult block or None."""
    if not installed(app):
        return None
    from .hookbus import HookResult

    why = await pre_tool(app, ctx.session_id, name, args, cwd=ctx.folder)
    return HookResult(action="block", reason=why, gate="guardrails") if why else None


def fallback_post_tool(app: Any, ctx: Any, name: str, args: dict, text: str) -> None:
    tool_result(app, ctx.session_id, name, args, text, cwd=ctx.folder)


# ---------------------------------------------------------------------------------- child environment


def env(app: Any, sid: str | None, work_dir: Path | str | None = None) -> dict[str, str]:
    """Extra variables for an agent subprocess's environment: the decoy secrets (fakes, never real
    ones; only when guardrails are installed) plus the kill-switch session marker. Merge them AFTER
    any allowlist filtering."""
    if not sid:
        return {}
    out: dict[str, str] = {}
    if installed(app):
        from . import honeytokens

        try:
            if work_dir is not None:
                honeytokens.ensure(app, sid, work_dir=work_dir)
            out.update(honeytokens.agent_env(app, sid))
        except Exception:
            log.warning("guardrails: decoy env failed", exc_info=True)
    try:
        from . import kill_switch

        out.update(kill_switch.agent_env_marker(sid))
    except Exception:
        log.warning("guardrails: kill-switch marker failed", exc_info=True)
    return out


# --------------------------------------------------------------------------------------- session delete


async def forget_session(app: Any, sid: str) -> None:
    """The session was deleted: drop its snapshots, decoys and in-memory state. Never raises."""
    from . import honeytokens, taint, test_guard, tool_hints, turn_snapshots, unity_refs

    _LAST_SNAPSHOT.pop(sid, None)
    _END_SNAPSHOT.pop(sid, None)
    _CODEX_NOTED.discard(sid)
    for fn in (lambda: tool_hints.forget(sid), lambda: unity_refs.forget(sid), lambda: taint.reset_turn(app, sid),
               lambda: test_guard._STATES.pop(sid, None)):
        try:
            fn()
        except Exception:
            log.warning("guardrails: forget failed", exc_info=True)
    for fn in (turn_snapshots.forget_session, honeytokens.purge):
        try:
            await asyncio.to_thread(fn, app, sid)
        except Exception:
            log.warning("guardrails: cleanup failed for %s", sid, exc_info=True)
