"""Mid-turn skill hints and steering raw Unity editor commands through headless-ops' unity.sh.

Pure helpers the Claude Code PreToolUse hook can call (see `pre_tool_advice`):

- `skill_hint`: what the agent is about to do -> a one-line "load skill X" hint, once per skill per turn.
- `unity_command_advice`: a raw `Unity -batchmode ...` Bash command -> deny with the exact `unity.sh`
  equivalent (watchdog, RESULT line), or allow with a `--timeout` recommendation when it can't be mapped.
"""
from __future__ import annotations

import os
import re
import shlex
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

# --------------------------------------------------------------------------- skill hints

# (tool names, field to test, regex, skills in preference order, what the agent is doing)
# First matching rule with an eligible skill wins. `field`: "command" (Bash), "path" (file_path),
# "text" (content / new_string / edits), "any" (path + text + command).
HINT_RULES: tuple[tuple[frozenset[str], str, str, tuple[str, ...], str], ...] = (
    (frozenset({"Bash"}), "command", r"-runTests\b|unity\.sh\s+(?:\S+\s+)*test\b",
     ("headless-ops", "play-verify"), "Unity test run"),
    (frozenset({"Bash"}), "command", r"-testPlatform\s+PlayMode|unity\.sh\s+(?:\S+\s+)*test\s+playmode",
     ("play-verify",), "Unity playmode test run"),
    (frozenset({"Bash"}), "command", r"unity\.sh\s+(?:\S+\s+)*compile\b|\berror CS\d{4}",
     ("compile-fix-loop",), "Unity compile check"),
    (frozenset({"Bash"}), "command", r"comfy|workflow_api|\bgen_art\b|asset[_-]?batch",
     ("asset-pipeline",), "art batch run"),
    (frozenset({"Edit", "Write", "MultiEdit"}), "path", r"\.asmdef$",
     ("compile-fix-loop",), "assembly definition edit"),
    (frozenset({"Edit", "Write", "MultiEdit"}), "path", r"\.(?:unity|prefab)$",
     ("scene-prefab-safety",), "scene/prefab YAML edit"),
    (frozenset({"Edit", "Write", "MultiEdit"}), "text", r"Rigidbody2D|\bAddForce(?:2D)?\b|OnCollision(?:Enter|Stay|Exit)2D|FixedUpdate",
     ("physics-doctor",), "physics code edit"),
    (frozenset({"Edit", "Write", "MultiEdit"}), "text", r"PlayerPrefs|persistentDataPath|JsonUtility\.(?:To|From)Json|\bSaveGame\b|\bSaveData\b",
     ("save-safety",), "save/load code edit"),
    (frozenset({"Edit", "Write", "MultiEdit"}), "any", r"comfy|workflow_api",
     ("asset-pipeline",), "art pipeline edit"),
)
_COMPILED = tuple((tools, field, re.compile(rx, re.I if field != "text" else 0), skills, what)
                  for tools, field, rx, skills, what in HINT_RULES)


def _fields(tool_input: dict) -> dict[str, str]:
    command = str(tool_input.get("command") or "")
    path = str(tool_input.get("file_path") or tool_input.get("path") or "")
    texts = [str(tool_input.get(k) or "") for k in ("content", "new_string", "new_str")]
    for e in tool_input.get("edits") or []:
        if isinstance(e, dict):
            texts.append(str(e.get("new_string") or ""))
    text = "\n".join(t for t in texts if t)
    return {"command": command, "path": path, "text": text, "any": "\n".join((path, text, command))}


def skill_hint(session_skills_state: dict, tool_name: str, tool_input: dict | None,
               available: set[str] | frozenset[str] | None = None) -> str | None:
    """One-line hint naming a relevant skill the agent hasn't loaded, or None.

    `session_skills_state`: {"loaded": [names], "hinted": set (this turn; updated here), "available": [names]}.
    `available` (or state["available"]) limits hints to skills that exist; None = don't check.
    """
    state = session_skills_state
    loaded = set(state.get("loaded") or ())
    hinted = state.setdefault("hinted", set())
    if not isinstance(hinted, set):
        hinted = state["hinted"] = set(hinted)
    avail = available if available is not None else state.get("available")
    avail = set(avail) if avail is not None else None
    f = _fields(tool_input or {})
    for tools, field, rx, skills, what in _COMPILED:
        if tool_name not in tools or not rx.search(f[field]):
            continue
        for skill in skills:
            if skill in loaded or skill in hinted or (avail is not None and skill not in avail):
                continue
            hinted.add(skill)
            return f"Before this {what}, load skill {skill} with read_skill('{skill}')."
    return None


# --------------------------------------------------------------------------- raw Unity commands

_UNITY_BIN = re.compile(r"(?:Unity\.app/Contents/MacOS/Unity|(?:^|[\\/])Unity(?:\.exe)?)$", re.I)
_WRAPPERS = {"nohup", "time", "exec", "command", "caffeinate", "env", "sudo", "arch"}
_OPS = {";", "&&", "||", "|", "&", "(", ")"}
# Unity flags that take a value (everything else is a bare flag).
_VALUE_FLAGS = {"-projectPath", "-logFile", "-executeMethod", "-testPlatform", "-testFilter", "-testCategory",
                "-assemblyNames", "-testResults", "-buildTarget", "-activeBuildProfile", "-buildProfile",
                "-username", "-password", "-serial", "-batchmodeTimeout", "-customBuildTarget", "-build"}
# Flags that mean the run does something beyond opening and compiling the project.
_ACTION_FLAGS = {"-runTests", "-executeMethod", "-buildTarget", "-build", "-buildWindows64Player", "-buildOSXUniversalPlayer",
                 "-buildLinux64Player", "-exportPackage", "-importPackage", "-createProject", "-returnlicense",
                 "-createManualActivationFile", "-activeBuildProfile", "-buildProfile"}
TIMEOUT_TIP = ("Unity batchmode has no timeout of its own: a hung run can block for good. "
               "Prefer `<skills>/headless-ops/scripts/unity.sh ... --timeout SEC`, or wrap this in `timeout SEC`.")


def _newlines_to_semicolons(command: str) -> str:
    """Unquoted newlines separate commands; shlex would treat them as plain whitespace."""
    out: list[str] = []
    quote = ""
    i = 0
    while i < len(command):
        c = command[i]
        if quote:
            if c == "\\" and quote == '"' and i + 1 < len(command):
                out.append(c + command[i + 1])
                i += 2
                continue
            if c == quote:
                quote = ""
            out.append(c)
        elif c == "\\" and i + 1 < len(command):
            if command[i + 1] == "\n":  # line continuation
                out.append(" ")
            else:
                out.append(c + command[i + 1])
            i += 2
            continue
        elif c in "'\"":
            quote = c
            out.append(c)
        elif c == "\n":
            out.append(" ; ")
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _segments(command: str) -> list[list[str]]:
    command = _newlines_to_semicolons(command)
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()")
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return []
    segs: list[list[str]] = [[]]
    for t in toks:
        if t and set(t) <= set(";&|()") and t in _OPS | {"&&", "||", ";;"}:
            segs.append([])
        else:
            segs[-1].append(t)
    return [s for s in segs if s]


def _command_start(seg: list[str]) -> int:
    """Index of the program a segment runs (skipping VAR=x, nohup/time/env/timeout N wrappers), or -1."""
    i = 0
    while i < len(seg):
        t = seg[i]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or t in _WRAPPERS:
            i += 1
        elif os.path.basename(t) in ("timeout", "gtimeout"):
            i += 1
            while i < len(seg) and seg[i].startswith("-"):
                i += 1
            i += 1  # the duration
        else:
            return i
    return -1


def _find_unity(command: str, cwd: str | None = None) -> tuple[list[str], str | None] | None:
    """(Unity argument list, effective cwd) of the first raw editor invocation in a command line, or None.
    The cwd starts as `cwd` and follows any `cd <path>` segment before the Unity call."""
    cur = cwd
    for seg in _segments(command):
        i = _command_start(seg)
        if i < 0:
            continue
        if seg[i] == "cd":
            args = [a for a in seg[i + 1:] if not a.startswith("-")]
            if args and args[0] != "-":
                target = Path(args[0]).expanduser()
                if not target.is_absolute() and cur:
                    target = Path(cur) / target
                cur = str(target)
            continue
        if _UNITY_BIN.search(seg[i]):
            return seg[i + 1:], cur
    return None


def _parse_flags(args: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    i = 0
    while i < len(args):
        a = args[i]
        if a in _VALUE_FLAGS and i + 1 < len(args):
            out[a] = args[i + 1]
            i += 2
            continue
        if a.startswith("-"):
            out[a] = True
        i += 1
    return out


def _same_dir(a: str, b: str, cwd: str | None = None) -> bool:
    """Is path `a` (relative ones resolved against `cwd`, the command's effective directory) the same as `b`?"""
    pa = Path(a).expanduser()
    if not pa.is_absolute() and cwd:
        pa = Path(cwd).expanduser() / pa
    try:
        return pa.resolve() == Path(b).expanduser().resolve()
    except OSError:
        return os.path.normpath(str(pa)) == os.path.normpath(b)


def _allow(reason: str = "") -> dict:
    return {"decision": "allow", "reason": reason, "rewrite": None}


def unity_command_advice(command: str, project_dir: str | None, unity_sh_path: str | None) -> dict:
    """Judge one Bash command. Non-Unity commands (and commands already using unity.sh) are always allowed
    with an empty reason. A raw `Unity -batchmode` run is denied with the exact unity.sh equivalent when one
    exists, else allowed with a `--timeout` recommendation."""
    found = _find_unity(command or "", project_dir)
    if found is None:
        return _allow()
    args, cwd = found
    flags = _parse_flags(args)
    if "-batchmode" not in flags:
        return _allow()  # an interactive editor launch is none of our business
    proj = flags.get("-projectPath")
    if proj and project_dir and isinstance(proj, str) and not _same_dir(proj, project_dir, cwd):
        return _allow()  # another project: not this session's
    sh = str(unity_sh_path) if unity_sh_path and Path(unity_sh_path).is_file() else None
    if not sh:
        return _allow("Unity batchmode run without unity.sh. " + TIMEOUT_TIP)

    parts: list[str] = []
    if project_dir:
        parts += ["--project", project_dir]
    if isinstance(flags.get("-logFile"), str) and flags["-logFile"] != "-":
        parts += ["--log", flags["-logFile"]]
    if "-accept-apiupdate" in flags:
        parts.append("--accept-apiupdate")

    sub: list[str] | None = None
    if "-runTests" in flags:
        plat = str(flags.get("-testPlatform") or "EditMode").lower()
        mode = "playmode" if plat.startswith("play") else "editmode" if plat.startswith("edit") else None
        if mode:
            sub = ["test", mode]
            for flag, opt in (("-testFilter", "--filter"), ("-testCategory", "--category"),
                              ("-assemblyNames", "--assembly"), ("-testResults", "--results")):
                if isinstance(flags.get(flag), str):
                    sub += [opt, flags[flag]]
    elif isinstance(flags.get("-executeMethod"), str):
        sub = ["exec", flags["-executeMethod"]]
        if "-quit" not in flags and not flags["-executeMethod"].startswith("Harness.Headless.HarnessCli."):
            sub.append("--no-quit")
        # unity.sh exec forwards unknown args verbatim; pass the user's own (non-managed) ones through.
        managed = _VALUE_FLAGS | {"-batchmode", "-quit", "-nographics", "-executeMethod", "-accept-apiupdate"}
        extra, i = [], 0
        while i < len(args):
            if args[i] in managed:
                i += 2 if args[i] in _VALUE_FLAGS else 1
            else:
                extra.append(args[i])
                i += 1
        sub[2:2] = extra
    elif not (set(flags) & _ACTION_FLAGS):
        sub = ["compile"]

    if sub is None:
        return _allow("This Unity batchmode run has no unity.sh equivalent. " + TIMEOUT_TIP.replace(
            "<skills>/headless-ops/scripts/unity.sh", sh))
    rewrite = " ".join(shlex.quote(x) for x in [sh, *parts, *sub])
    reason = (f"Don't call the Unity binary directly: it has no timeout and no RESULT line. Run this instead:\n"
              f"  {rewrite}\n(add --timeout SEC to change the watchdog; if it prints nothing for 3 minutes, "
              f"stop it and read Logs/harness/last.log)")
    return {"decision": "deny", "reason": reason, "rewrite": rewrite}


# --------------------------------------------------------------------------- hook integration

_TURN_STATE: OrderedDict[str, dict] = OrderedDict()  # session id -> {"hinted": set(), "touched": monotonic}
_MAX_SESSIONS = 64
_STATE_TTL = 6 * 3600.0
_SKILLS_TTL = 60.0
_SKILLS_CACHE: dict[str, Any] = {"at": -1e18, "names": set()}
_now = time.monotonic


def reset_turn(session_id: str) -> None:
    """Call when a new turn starts, so each skill can be hinted once more."""
    _TURN_STATE.pop(session_id, None)


def forget(session_id: str) -> None:
    """Drop a session's state (call when the session is deleted)."""
    _TURN_STATE.pop(session_id, None)


def _turn_state(sid: str) -> dict:
    """The session's state, most-recently-used last; stale and surplus sessions are dropped."""
    now = _now()
    for k in [k for k, v in _TURN_STATE.items() if now - v.get("touched", now) > _STATE_TTL]:
        del _TURN_STATE[k]
    st = _TURN_STATE.get(sid)
    if st is None:
        st = _TURN_STATE[sid] = {"hinted": set()}
    st["touched"] = now
    _TURN_STATE.move_to_end(sid)
    while len(_TURN_STATE) > _MAX_SESSIONS:
        _TURN_STATE.popitem(last=False)
    return st


def _available_skills() -> set[str]:
    from ..skills import list_skills

    now = _now()
    if now - _SKILLS_CACHE["at"] > _SKILLS_TTL:
        _SKILLS_CACHE["names"] = {s["name"] for s in list_skills()}
        _SKILLS_CACHE["at"] = now
    return _SKILLS_CACHE["names"]


def _unity_sh_for(project_dir: str) -> str | None:
    from ..skills import builtin_skills_dir, user_skills_dir

    for root in (Path(project_dir) / ".claude" / "skills", user_skills_dir(), builtin_skills_dir()):
        p = Path(root) / "headless-ops" / "scripts" / "unity.sh"
        if p.is_file():
            return str(p)
    return None


def pre_tool_advice(app: Any, session: dict, tool_name: str, tool_input: dict | None) -> dict:
    """What the PreToolUse hook should add for one tool call.

    Returns {"decision": "allow"|"deny", "reason": str, "additional_context": str|None, "rewrite": str|None}.
    "deny": return permissionDecision deny with `reason` (the model sees it and reruns via unity.sh).
    "allow" + additional_context: return hookSpecificOutput.additionalContext (Claude Code shows it to the
    model next to the tool result). Switches: [claude_code] tool_hints, unity_steering (default on)."""
    out = {"decision": "allow", "reason": "", "additional_context": None, "rewrite": None}
    tool_input = tool_input if isinstance(tool_input, dict) else {}
    cfg = dict(getattr(getattr(app, "config", None), "claude_code", None) or {})
    folder = session.get("folder") or None
    sid = str(session.get("id") or "")

    if cfg.get("unity_steering", True) and tool_name == "Bash" and folder:
        from .unity_bridge import is_unity_project

        if is_unity_project(folder):
            adv = unity_command_advice(str(tool_input.get("command") or ""), str(folder), _unity_sh_for(str(folder)))
            out.update(decision=adv["decision"], reason=adv["reason"], rewrite=adv["rewrite"])
            if adv["decision"] == "deny":
                return out

    if cfg.get("tool_hints", True):
        settings = session.get("settings") or {}
        loaded = set(settings.get("loaded_skills") or ()) | set(settings.get("skills") or ())
        st = _turn_state(sid)
        st["loaded"] = loaded
        st["available"] = _available_skills()
        hint = skill_hint(st, tool_name, tool_input)
        if hint:
            out["additional_context"] = hint
    return out
