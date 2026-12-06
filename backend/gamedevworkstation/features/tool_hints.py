"""Mid-turn skill hints and steering raw Unity editor commands through headless-ops' unity.sh.

Pure helpers the Claude Code PreToolUse hook can call (see `pre_tool_advice`):

- `skill_hint`: what the agent is about to do -> a one-line "load skill X" hint, once per skill per turn.
- `unity_command_advice`: a raw `Unity -batchmode ...` Bash command -> deny with the exact `unity.sh`
  equivalent (watchdog, RESULT line), or allow with a `--timeout` recommendation when it can't be mapped.
- `move_advice`: a raw shell `mv` / `git mv` / `cp`+`rm` of an asset under Assets/ (or Packages/) that has a
  `.meta`, or of a `.meta` itself -> deny with the AssetDatabase.MoveAsset route (unity.sh exec
  HarnessCli.MoveAsset, or MCP manage_asset move). Moves of files without a `.meta` stay allowed.
  Also denied: `unlink` / `trash` / `perl -pi` / `awk > ` / `mv t X.meta` on assets and .meta, Finder
  `osascript` moves/deletes, archive extraction into Assets/Packages, and git commands that rewrite the working
  tree (`git clean -f`, `checkout`/`restore` of a folder or `.`, `stash -u`, `reset --hard`).
  NOT analysable, so allowed: running a script that does moves (`./mover.sh`, `make`, `python tool.py`). The
  turn-end unity_refs reference check plus the turn-snapshot rollback are the backstop for those.
- `bash_advice`: both of the above for one Bash command (what a non-Claude-Code harness's run_command calls).
"""
from __future__ import annotations

import glob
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


# Shell grammar words that precede a command (`{ mv ...; }`, `if c; then mv ...; fi`, `for ..; do mv ..; done`).
_GRAMMAR = {"{", "}", "!", "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "coproc", "select"}
# Wrappers that run the rest of the line as a command, with the flags that take a separate value.
_WRAP_VALUE_FLAGS = {"nice": {"-n", "--adjustment"}, "env": {"-u", "-C", "-S", "--unset", "--chdir"},
                     "timeout": {"-k", "-s", "--kill-after", "--signal"}, "caffeinate": {"-t", "-w"},
                     "xargs": {"-n", "-I", "-P", "-L", "-s", "-d", "-E", "-a", "-R", "-S"},
                     "sudo": {"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U"}, "time": {"-f", "-o"}, "arch": {"-arch"},
                     "ionice": {"-c", "-n", "-p"}, "stdbuf": {"-i", "-o", "-e"}}
_ARM_ARCH = re.compile(r"^-(arm64|arm64e|x86_64|i386)$")


def _command_start(seg: list[str], through_xargs: bool = False) -> int:
    """Index of the program a segment runs (skipping VAR=x, grammar words, `function f`, and nohup/time/env/nice/
    timeout/caffeinate/arch/xargs wrappers with their flags), or -1."""
    i = 0
    while i < len(seg):
        t = seg[i]
        base = os.path.basename(t)
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or t in _GRAMMAR:
            i += 1
        elif t == "function":
            i += 2  # the function name
        elif base == "xargs" and not through_xargs:
            return i  # the move/coarse checks judge xargs itself (its operands come from a pipe)
        elif t in _WRAPPERS or base in _WRAP_VALUE_FLAGS or base in ("gtimeout", "gnice"):
            i += 1
            vals = _WRAP_VALUE_FLAGS.get(base.lstrip("g") if base.startswith("g") and base != "grep" else base, set())
            while i < len(seg) and (seg[i].startswith("-") or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", seg[i])):
                if seg[i] == "--":
                    i += 1
                    break
                i += 2 if seg[i] in vals else 1
            if base in ("timeout", "gtimeout"):
                i += 1  # the duration
        else:
            return i
    return -1


def _shell_payload(prog: str, args: list[str]) -> str | None:
    """The command string a `sh -c '...'` / `bash -lc ...` / `eval ...` / here-string runs, else None."""
    if prog == "eval":
        return " ".join(args)
    if prog in _SHELLS:
        for k, a in enumerate(args):
            if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", a) and k + 1 < len(args):
                return args[k + 1]
            if a == "<<<" and k + 1 < len(args):
                return args[k + 1]
    return None


def _find_unity(command: str, cwd: str | None = None, depth: int = 0) -> tuple[list[str], str | None] | None:
    """(Unity argument list, effective cwd) of the first raw editor invocation in a command line, or None.
    The cwd starts as `cwd` and follows any `cd <path>` segment before the Unity call; `sh -c`, `bash -c`,
    `eval` payloads are searched too."""
    cur = cwd
    for seg in _segments(command):
        i = _command_start(seg, through_xargs=True)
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
        payload = _shell_payload(os.path.basename(seg[i]), seg[i + 1:])
        if payload and depth < 4 and (found := _find_unity(payload, cur, depth + 1)):
            return found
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


# --------------------------------------------------------------------------- raw asset moves

_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}
_MOVE_METHOD = "Harness.Headless.HarnessCli.MoveAsset"


def _path_args(args: list[str]) -> tuple[list[str], str | None]:
    """(operands, -t target dir) of an mv/cp/rm argument list."""
    ops: list[str] = []
    target: str | None = None
    i, end = 0, False
    while i < len(args):
        a = args[i]
        if end or not a.startswith("-") or a == "-":
            ops.append(a)
        elif a == "--":
            end = True
        elif a == "-t" and i + 1 < len(args):
            target = args[i + 1]
            i += 1
        elif a.startswith("--target-directory="):
            target = a.split("=", 1)[1]
        i += 1
    return ops, target


def _resolve(tok: str, cwd: str | None) -> list[Path]:
    """A command-line path token as absolute paths (globs expanded). `$VAR` / `$(...)` can't be judged: []."""
    if "$" in tok or "`" in tok:
        return []
    p = os.path.expanduser(tok)
    if not os.path.isabs(p):
        if not cwd:
            return []
        p = os.path.join(cwd, p)
    hits = glob.glob(p) if any(c in p for c in "*?[") else [p]
    return [Path(os.path.normpath(h)) for h in hits]


def _rel_in_project(path: Path, project: Path) -> str | None:
    """`Assets/...` / `Packages/...` posix path of `path` when it lies in those trees of the project, else None."""
    for cand in (path, Path(os.path.realpath(path))):
        for root in (project, Path(os.path.realpath(project))):
            try:
                rel = cand.relative_to(root)
            except ValueError:
                continue
            parts = rel.parts
            if parts and parts[0] in ("Assets", "Packages"):
                return rel.as_posix()
    return None


def _unity_managed(path: Path, project: Path) -> str | None:
    """Project-relative path when `path` is an asset that has a .meta, or is a .meta file; else None."""
    rel = _rel_in_project(path, project)
    if not rel or rel in ("Assets", "Packages"):
        return None
    if rel.endswith(".meta"):
        return rel
    meta = Path(str(path) + ".meta")
    return rel if meta.exists() or Path(os.path.realpath(path) + ".meta").exists() else None


def _alternative(srcs: list[tuple[str, Path]], dest_rel: str | None, dest_is_dir: bool, sh: str | None,
                 project: str, rename_only: bool = False) -> str:
    lines = ["Don't move Unity assets with the shell. A file moved without its .meta gets a NEW GUID and every "
             "scene/prefab/material that references it breaks; with the editor open the importer can also "
             "see the file before its .meta. Use the AssetDatabase instead:"]
    cmds: list[str] = []
    mcp: list[str] = []
    for rel, p in srcs:
        if rel.endswith(".meta"):
            continue
        if dest_rel is None:
            continue
        dst = dest_rel
        if dest_is_dir or len(srcs) > 1:
            dst = f"{dest_rel.rstrip('/')}/{os.path.basename(rel)}"
        if not dst.startswith(("Assets/", "Packages/")):
            continue
        if sh:
            cmds.append(" ".join(shlex.quote(x) for x in [sh, "--project", project, "exec", _MOVE_METHOD,
                                                          "-src", rel, "-dst", dst]))
        action = "rename" if os.path.dirname(rel) == os.path.dirname(dst) else "move"
        mcp.append(f'manage_asset(action="{action}", path="{rel}", destination="{dst}")')
    if mcp:
        lines.append("- Editor open (MCP for Unity): " + "; ".join(mcp))
    if cmds:
        lines.append("- Editor closed (batchmode, moves the file AND its .meta, keeps the GUID):")
        lines += [f"    {c}" for c in cmds]
        lines.append("  (needs the HarnessCli templates, harness-version 5+: if unity.sh answers needs_harness / missing "
                     "method, use the `unity` tool with op=install_harness, then retry)")
    if not (mcp or cmds):
        lines.append("- `AssetDatabase.MoveAsset(oldPath, newPath)` / `RenameAsset`, "
                     "or manage_asset(action=\"move\"|\"rename\"|\"delete\"). Never touch a .meta by hand; "
                     "to restore one use `git checkout -- <file>.meta`.")
    lines.append("If neither route is available, stop and ask the user to move it in the Project window.")
    return "\n".join(lines)


def _move_segments(command: str, project_dir: str | None, cwd0: str | None, depth: int = 0):
    """Yield (program, args, cwd) for every simple command; follows `cd` and `sh -c '...'`."""
    cur = cwd0
    for seg in _segments(command):
        i = _command_start(seg)
        if i < 0:
            continue
        prog, args = os.path.basename(seg[i]), seg[i + 1:]
        if prog == "cd":
            a = [x for x in args if not x.startswith("-")]
            if a and a[0] != "-":
                t = Path(a[0]).expanduser()
                cur = str(t if t.is_absolute() or not cur else Path(cur) / t)
            yield "cd", args, cur
            continue
        if depth < 4 and (payload := _shell_payload(prog, args)) is not None:
            yield prog, args, cur
            yield from _move_segments(payload, project_dir, cur, depth + 1)
            continue
        if prog == "git":
            j = 0
            while j < len(args) and args[j].startswith("-"):
                j += 2 if args[j] in ("-C", "-c", "--git-dir", "--work-tree") else 1
            if j < len(args) and args[j] in ("mv", "rm", "clean", "checkout", "restore", "reset", "stash", "switch"):
                prog, args = "git " + args[j], args[j + 1:]
            else:
                continue
        yield prog, args, cur


_TREE_DENY = ("This can delete or regenerate .meta files (and the assets they belong to) across the project; use the "
              "Rewind / turn snapshot to undo changes, or ask the user. To restore one file, name it: "
              "`git checkout -- <file>`.")


def _pathspec_is_broad(spec: list[str], project: Path, cwd: str | None) -> bool:
    """No pathspec, `.`, `:/`, or a folder (Assets, Packages, any directory under them)."""
    if not spec:
        return True
    for t in spec:
        if t in (".", "./", ":/", "*", ":/.", ".."):
            return True
        for p in _resolve(t, cwd or str(project)):
            if p == project or str(p) == os.path.realpath(project):
                return True
            rel = _rel_in_project(p, project)
            if rel in ("Assets", "Packages") or (rel and p.is_dir()):
                return True
    return False


def _git_tree_advice(sub: str, args: list[str], project: Path, cwd: str | None) -> str | None:
    """Deny reason for a git command that rewrites the working tree of a Unity project, else None."""
    rest = args  # arguments after the subcommand
    flags = [a for a in rest if a.startswith("-") and a != "--"]
    short = "".join(a[1:] for a in flags if not a.startswith("--"))
    spec = [a for a in rest if not a.startswith("-")]
    if "--" in rest:
        spec = rest[rest.index("--") + 1:]
    if sub == "reset":
        if "--hard" in flags:
            return "`git reset --hard` rewrites the whole working tree. " + _TREE_DENY
        return None
    if sub == "stash":
        if spec[:1] and spec[0] not in ("push", "save"):
            return None
        if any(a in ("--include-untracked", "--all") for a in flags) or re.search(r"[ua]", short):
            return "`git stash -u/-a` removes untracked files, including new .meta files. " + _TREE_DENY
        return None
    if sub == "clean":
        if "--dry-run" in flags or "n" in short:
            return None
        if "--force" in flags or "f" in short:
            if _pathspec_is_broad(spec, project, cwd):
                return "`git clean -f` deletes untracked files, including new .meta files. " + _TREE_DENY
        return None
    if sub in ("checkout", "restore", "switch"):
        if sub != "restore" and not ("--" in rest or "--force" in flags or "f" in short or spec[:1] == ["."]):
            return None  # branch switch / `checkout -b`: not a bulk rewrite of this check
        if sub == "switch":
            return "`git switch --force` discards local changes. " + _TREE_DENY if ("--force" in flags or "f" in short or "--discard-changes" in flags) else None
        if sub == "checkout" and ("--force" in flags or "f" in short) and not spec:
            return "`git checkout -f` discards local changes. " + _TREE_DENY
        if sub == "restore" and "--staged" in flags and "--worktree" not in flags and "W" not in short:
            return None
        if _pathspec_is_broad(spec, project, cwd):
            return f"`git {sub}` of a whole folder / the project rewrites many files. " + _TREE_DENY
    return None


def _extract_advice(prog: str, args: list[str], project: Path, cwd: str | None) -> str | None:
    """Deny reason for an archive extraction into Assets/ or Packages/ (overwrites assets and their .meta GUIDs)."""
    ops = [a for a in args if not a.startswith("-")]
    dest: str | None = None
    for i, a in enumerate(args):
        if prog == "unzip" and a == "-d" and i + 1 < len(args):
            dest = args[i + 1]
        elif prog == "unzip" and a.startswith("-d") and len(a) > 2:
            dest = a[2:]
        elif prog in ("tar", "bsdtar") and a in ("-C", "--directory") and i + 1 < len(args):
            dest = args[i + 1]
        elif prog in ("tar", "bsdtar") and a.startswith("--directory="):
            dest = a.split("=", 1)[1]
        elif prog == "7z" and a.startswith("-o"):
            dest = a[2:]
        elif prog == "ditto" and a in ("-x", "-xk") and ops:
            dest = ops[-1]
    if prog in ("tar", "bsdtar"):
        extracting = any(a == "--extract" or (a.startswith("-") and not a.startswith("--") and "x" in a) or
                         (not a.startswith("-") and i == 0 and "x" in a) for i, a in enumerate(args))
        if not extracting:
            return None
    elif prog in ("7z", "7za"):
        if not args or args[0] not in ("x", "e"):
            return None
    elif prog == "ditto" and dest is None:
        return None
    if dest is None:
        dest = "."
    if "$" in dest or "`" in dest:
        return None
    for p in _resolve(dest, cwd or str(project)):
        rel = _rel_in_project(p, project)
        if rel is not None or p == project / "Assets" or p == project / "Packages":
            return ("Extracting an archive into Assets/ or Packages/ overwrites existing assets and their .meta "
                    "files (GUIDs) behind the AssetDatabase's back. Extract into a temporary folder outside the "
                    "project, then copy only the new files in (without their .meta) or import a .unitypackage with "
                    "AssetDatabase.ImportPackage. " + _COARSE_ADVICE)
    return None


def move_advice(command: str, project_dir: str | None, unity_sh_path: str | None = None) -> dict:
    """Judge one Bash command for raw moves of Unity assets. Returns the same dict as `unity_command_advice`
    ({"decision", "reason", "rewrite"}). Denied: `mv` / `git mv` of an asset under Assets/ or Packages/ that has a
    .meta, or of a .meta file; `cp` of a .meta; `cp` of such an asset followed by `rm` of it (a manual move);
    `rm` of a lone .meta. Everything else (files without a .meta, paths outside Assets/) is allowed."""
    if not command or not project_dir:
        return _allow()
    project = Path(project_dir).expanduser()
    sh = str(unity_sh_path) if unity_sh_path and Path(unity_sh_path).is_file() else None
    cp_srcs: list[tuple[str, Path]] = []
    rm_paths: list[tuple[str, Path]] = []
    for prog, args, cwd in _move_segments(command, project_dir, project_dir):
        ops, target = _path_args(args)
        if prog.startswith("git ") and (why := _git_tree_advice(prog[4:], args, project, cwd)):
            return _deny(why)
        if prog in ("mv", "cp", "install") and (dst := (target or (ops[-1] if len(ops) >= 2 else None))) and \
                dst.endswith(".meta") and (_rel_in_project(Path(os.path.normpath(os.path.join(cwd or str(project), dst))),
                                                           project) or "$" in dst):
            return _meta_deny(f"{prog} onto a .meta")
        if prog == "osascript" and re.search(r"\bFinder\b|System Events", " ".join(args)) and \
                re.search(r"\b(delete|move|duplicate|trash|set name)\b", " ".join(args), re.I):
            return _deny("Don't move/delete files through Finder scripting (osascript): it bypasses the AssetDatabase "
                         "and leaves .meta files behind. " + _COARSE_ADVICE)
        if prog in ("unzip", "tar", "bsdtar", "ditto", "7z", "7za") and (why := _extract_advice(prog, args, project, cwd)):
            return _deny(why)
        if prog in ("unlink", "trash", "srm", "shred"):
            prog = "rm"
        if prog in ("mv", "git mv"):
            if target:
                srcs_tok, dest_tok = ops, target
            elif len(ops) >= 2:
                srcs_tok, dest_tok = ops[:-1], ops[-1]
            else:
                continue
            managed = [(rel, p) for tok in srcs_tok for p in _resolve(tok, cwd)
                       if (rel := _unity_managed(p, project))]
            if not managed:
                continue
            dest_rel, dest_is_dir = None, dest_tok.endswith("/")
            for dp in _resolve(dest_tok, cwd)[:1]:
                dest_rel = _rel_in_project(dp, project)
                dest_is_dir = dest_is_dir or dp.is_dir()
            reason = _alternative(managed, dest_rel, dest_is_dir, sh, str(project))
            if any(r.endswith(".meta") for r, _ in managed):
                reason = ("Moving or renaming a .meta file by hand detaches it from its asset (new GUID, broken "
                          "references).\n" + reason)
            return {"decision": "deny", "reason": reason, "rewrite": None}
        if prog == "cp":
            srcs_tok = ops if target else ops[:-1]
            for tok in srcs_tok:
                for p in _resolve(tok, cwd):
                    rel = _unity_managed(p, project)
                    if rel and rel.endswith(".meta"):
                        return {"decision": "deny", "reason": "Don't copy a .meta file: the copy has the same GUID as "
                                "the original (duplicate GUIDs, Unity keeps one at random). Duplicate the asset with "
                                "manage_asset(action=\"duplicate\") or AssetDatabase.CopyAsset, or copy only the asset "
                                "(without its .meta) and let Unity create a fresh .meta.", "rewrite": None}
                    if rel:
                        cp_srcs.append((rel, p))
        elif prog in ("rm", "git rm"):
            for tok in ops:
                for p in _resolve(tok, cwd):
                    rel = _rel_in_project(p, project)
                    if rel and _deletes_unity_content(rel, p, project):
                        return {"decision": "deny", "reason": _delete_reason(rel, sh, str(project)), "rewrite": None}
                    if rel:
                        rm_paths.append((rel, p))
    for rel, _ in cp_srcs:
        if any(rel == r or rel.startswith(r.rstrip("/") + "/") for r, _ in rm_paths):
            return {"decision": "deny", "reason": _alternative([(rel, project / rel)], None, False, sh, str(project)) +
                    "\n(cp followed by rm is a manual move: the copy has no .meta.)", "rewrite": None}
    return _coarse_advice(command, project, sh)


# --------------------------------------------------------------------------- coarse (catch-all) steering

_ASSET_RX = re.compile(r"(?<![\w.-])(?:Assets|Packages)(?:/|\b)|\.meta\b")
_INTERP_RX = re.compile(r"^(python[\d.]*|pypy\d*|node(js)?|deno|bun|perl|ruby|php|lua|osascript|swift|pwsh|powershell|"
                        r"groovy|jshell|tclsh)$")
_CODE_RX = re.compile(
    r"shutil\.(move|rmtree|copytree)|os\.(rename|renames|replace|remove|unlink|rmdir|removedirs|system|popen|exec\w*|"
    r"spawn\w*)|\bsubprocess|\.rename\(|\.unlink\(|\.rmdir\(|\.rmtree\(|\brename(Sync)?\(|\bunlink(Sync)?\b|"
    r"\brm(Sync|dirSync)\b|child_process|execSync|spawnSync|\bsystem\(|\bexec\(|File\.(rename|delete)|FileUtils|"
    r"Deno\.(rename|remove)|fs\.(rename|move)|moveSync|\bmv\b|\brm\b|`")
_META_WRITE_RX = re.compile(r"write|truncate|open\(|\bsed\b|\bsub\(|gsub|replace\(|\bprint\s*>|>>?")
_DANGER_ARGS = {"mv", "rm", "rename", "unlink", "rmdir", "trash", "rsync", "sh", "bash", "zsh", "dash", "ksh", "eval",
                "sed", "perl", "ruby", "node", "ditto", "install", "tar", "truncate", "tee", "ln", "dd", "git", "cp"}
_REDIRECT_META_RX = re.compile(r"(?:>>?|of=)\s*['\"]?[^\s;&|'\"]*\.meta\b")
_NO_DEL_BASE = ("Assets", "Packages")

_COARSE_ADVICE = ("Move / rename / delete Unity assets only through the AssetDatabase: with the editor open "
                  "manage_asset(action=\"move\"|\"rename\"|\"delete\", path=..., destination=...); with it closed "
                  "`unity.sh exec Harness.Headless.HarnessCli.MoveAsset -src <Assets/..> -dst <Assets/..>` (moves the "
                  "file AND its .meta; for a delete, an Editor method that calls AssetDatabase.DeleteAsset). "
                  "If this command only touches non-asset files, spell the paths out literally (no variables, "
                  "$(...), eval, scripts) so it can be checked.")


def _is_interp(prog: str) -> bool:
    return bool(_INTERP_RX.match(prog))


def _deletes_unity_content(rel: str, path: Path, project: Path) -> bool:
    """rm of the Assets/Packages root, a .meta, an asset with a .meta, or a folder holding any .meta."""
    if rel in _NO_DEL_BASE or rel.endswith(".meta"):
        return True
    if Path(str(path) + ".meta").exists() or Path(os.path.realpath(path) + ".meta").exists():
        return True
    if path.is_dir():
        for n, (_r, _d, files) in enumerate(os.walk(path)):
            if n > 5000 or any(f.endswith(".meta") for f in files):
                return True
    return False


def _delete_reason(rel: str, sh: str | None, project: str) -> str:
    return (f"Don't delete Unity assets with the shell ({rel}). The .meta (the GUID) is left behind or goes away "
            "without the AssetDatabase knowing, and every scene/prefab/material that references the asset breaks. "
            "Delete through the AssetDatabase: manage_asset(action=\"delete\", path=\"" + rel + "\") with the editor "
            "open, or `unity.sh exec` an Editor method that calls AssetDatabase.DeleteAsset(\"" + rel + "\") "
            "(it removes the .meta too). To restore a .meta use `git checkout -- <file>.meta`. If it must go, ask the "
            "user to delete it in the Project window.")


def _deny(reason: str) -> dict:
    return {"decision": "deny", "reason": reason, "rewrite": None}


def _meta_deny(what: str) -> dict:
    return _deny(f"Don't edit .meta files by hand ({what}): the guid line ties every reference in the project to the "
                 "asset, and a hand edit (or an overwrite/truncate) breaks them. Change import settings through the "
                 "editor/AssetDatabase (manage_asset / AssetImporter), and restore a damaged .meta with "
                 "`git checkout -- <file>.meta`.")


def _coarse_advice(command: str, project: Path, sh: str | None) -> dict:
    """Catch-all for commands that mention Assets/ (or a .meta) AND use some move/rename/delete primitive the exact
    path logic above could not judge (variables, scripts, find -exec, xargs, eval, rsync --remove-source-files, ...).
    Conservative by design: the turn-end unity_refs comparison is the real backstop."""
    if not _ASSET_RX.search(command):
        return _allow()
    if _REDIRECT_META_RX.search(command):
        return _meta_deny("shell redirect into a .meta")
    cmds = list(_move_segments(command, str(project), str(project)))
    if not cmds:
        if re.search(r"\b(mv|rm|rename|unlink)\b", command):
            return _deny("Can't parse this command and it mentions Unity assets next to a move/delete. " + _COARSE_ADVICE)
        return _allow()
    unsure_cd = False
    ln_seen = False
    prim_seen = False
    for prog, args, _cwd in cmds:
        has_var = any("$" in a or "`" in a for a in args)
        if "$" in prog or "`" in prog:
            return _deny("This command runs something indirectly (" + prog + ") next to Unity assets. " + _COARSE_ADVICE)
        if prog == "cd":
            unsure_cd = unsure_cd or has_var
            continue
        if prog in ("mv", "git mv", "rm", "git rm", "unlink", "rmdir", "trash", "srm", "shred"):
            prim_seen = True
            if has_var or unsure_cd:
                return _deny(f"`{prog}` with variables / substitutions near Unity assets can't be checked "
                             "(it may move or delete assets and leave their .meta behind). " + _COARSE_ADVICE)
        elif prog == "rename":
            return _deny("`rename` near Unity assets: a renamed file without its .meta gets a new GUID. " + _COARSE_ADVICE)
        elif prog == "git clean" and not any(a == "--dry-run" or (re.match(r"^-[a-zA-Z]+$", a) and "n" in a) for a in args):
            return _deny("`git clean` deletes untracked files and .meta files under Assets. " + _COARSE_ADVICE)
        elif prog == "rsync":
            if any(a.startswith(("--remove", "--delete", "--del", "--move")) for a in args):
                return _deny("`rsync` that removes source / extra files near Unity assets. " + _COARSE_ADVICE)
            if any(a.endswith(".meta") for a in args):
                return _meta_deny("rsync onto a .meta")
        elif prog == "tar":
            if any(a.startswith("--remove-files") for a in args):
                return _deny("`tar --remove-files` deletes the originals. " + _COARSE_ADVICE)
            if any(a.endswith(".meta") for a in args):
                return _meta_deny("tar onto a .meta")
        elif prog in ("ditto", "install", "cp"):
            if any(a.endswith(".meta") for a in args[-1:]) and prog != "cp":
                return _meta_deny(f"{prog} onto a .meta")
            if prog == "cp" and any(a.endswith(".meta") for a in args[-1:]):
                return _meta_deny("cp onto a .meta")
        elif prog == "ln":
            ln_seen = True
        elif prog in ("find", "xargs", "env", "sudo", "nice", "ionice", "parallel", "watch"):
            if prog == "find" and any(a in ("-delete",) for a in args):
                return _deny("`find -delete` near Unity assets. " + _COARSE_ADVICE)
            bad = [a for a in args if os.path.basename(a) in _DANGER_ARGS or _is_interp(os.path.basename(a))]
            if bad:
                return _deny(f"`{prog} ... {bad[0]}` near Unity assets can move/delete/edit assets without their "
                             ".meta. " + _COARSE_ADVICE)
        elif prog in ("eval",):
            if any("$" in a or "`" in a for a in args):
                return _deny("`eval` of a variable near Unity assets. " + _COARSE_ADVICE)
        elif prog in _SHELLS:
            if "<<<" in args or "-c" in args:
                if has_var:
                    return _deny("A shell fed a variable near Unity assets. " + _COARSE_ADVICE)
        elif _is_interp(prog):
            if _CODE_RX.search(command):
                return _deny("An inline/heredoc script near Unity assets uses a file move/rename/delete or runs "
                             "commands. " + _COARSE_ADVICE)
            if ".meta" in command and _META_WRITE_RX.search(command):
                return _meta_deny("script writing a .meta")
            if any(re.match(r"^-[A-Za-z]*i", a) or a.startswith("--in-place") for a in args) and \
                    any(".meta" in a for a in args):
                return _meta_deny(f"`{prog} -i` on a .meta")
        elif prog in ("sed", "perl", "truncate", "tee", "dd", "ed", "ex", "awk", "gawk"):
            inplace = prog in ("truncate", "tee", "dd", "ed", "ex") or any(
                re.match(r"^-[A-Za-z]*i", a) or a.startswith(("--in-place", "inplace")) for a in args)
            if inplace and (any(".meta" in a for a in args) or (has_var and ".meta" in command)):
                return _meta_deny(f"`{prog}` on a .meta")
    if ln_seen and prim_seen:
        return _deny("A symlink next to a move/delete near Unity assets: the move would go through the link and "
                     "can't be checked. " + _COARSE_ADVICE)
    return _allow()


def meta_edit_advice(tool_name: str, tool_input: dict | None, project_dir: str | None) -> dict:
    """Write/Edit/MultiEdit of a .meta inside the project: allowed only when the `guid:` line stays identical."""
    ti = tool_input if isinstance(tool_input, dict) else {}
    fp = str(ti.get("file_path") or ti.get("path") or "")
    if not fp.endswith(".meta") or tool_name not in ("Write", "Edit", "MultiEdit", "NotebookEdit") or not project_dir:
        return _allow()
    guid_rx = re.compile(r"^\s*guid:\s*(\S*)", re.M)

    def guid(text: str) -> str | None:
        m = guid_rx.search(text or "")
        return m.group(1) if m else None

    try:
        old = Path(fp).read_text(encoding="utf-8", errors="replace")
    except OSError:
        old = None
    if tool_name == "Write":
        new = str(ti.get("content") or "")
        if old is not None and guid(old) is not None and guid(old) == guid(new):
            return _allow()
        return _meta_deny("a Write that creates the .meta or changes/drops its guid")
    edits = ti.get("edits") if tool_name == "MultiEdit" else [ti]
    for e in (edits if isinstance(edits, list) else []):
        o, n = str((e or {}).get("old_string") or ""), str((e or {}).get("new_string") or "")
        if guid_rx.findall(o) != guid_rx.findall(n):
            return _meta_deny("an Edit that touches the guid line")
        if old is not None and guid(old) is not None and "guid" in (o + n) and guid(o) != guid(n):
            return _meta_deny("an Edit that touches the guid line")
    return _allow()


def bash_advice(command: str, project_dir: str | None, unity_sh_path: str | None) -> dict:
    """`unity_command_advice` then `move_advice` for one Bash command: the first deny wins."""
    adv = unity_command_advice(command, project_dir, unity_sh_path)
    if adv["decision"] == "deny":
        return adv
    mv = move_advice(command, project_dir, unity_sh_path)
    return mv if mv["decision"] == "deny" else adv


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
            adv = bash_advice(str(tool_input.get("command") or ""), str(folder), _unity_sh_for(str(folder)))
            out.update(decision=adv["decision"], reason=adv["reason"], rewrite=adv["rewrite"])
            if adv["decision"] == "deny":
                return out

    if cfg.get("unity_steering", True) and tool_name in ("Write", "Edit", "MultiEdit", "NotebookEdit") and folder:
        from .unity_bridge import is_unity_project

        if str(tool_input.get("file_path") or "").endswith(".meta") and is_unity_project(folder):
            adv = meta_edit_advice(tool_name, tool_input, str(folder))
            if adv["decision"] == "deny":
                out.update(decision="deny", reason=adv["reason"])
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
