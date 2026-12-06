"""Held-out acceptance tests: tests the agent can neither read nor write, that GDW runs itself when the agent
says it is done.

A project marks folders as held out: `[security] held_out_globs` (default `**/HeldOut/**`, `**/Tests/HeldOut/**`)
plus, per project, `.gamedevworkstation/held_out.toml` (`globs = [...]` adds to the list, `filter = "..."` sets the
Unity test filter). That file is the agent's to read but never to write; it can only add globs, never run commands.

1. Refusal: `pre_tool_reason(app, sid, name, inp, cwd)` refuses any tool call that names a held-out path: file
   tools by path/glob/pattern words, shell commands by every word they resolve to (~, $HOME, quotes, `..`,
   symlinks, braces, wildcards expanded on disk, `cd` tracking), and anything with an unresolvable word
   ($VAR, $(..), backticks, `$'..'`, eval/xargs/an interpreter's code) that also names a held-out folder. Fails closed.
   Reaching them from an ANCESTOR is refused too (only in projects that really have held-out files): a recursive
   read/search/copy/archive (grep -r, rg, ag, find, tree, ls -R, git grep/archive/bundle/clone, cp/mv/rsync/ln/tar/zip,
   Claude Code's Grep/Glob) whose root contains one, unless the command excludes it (--exclude-dir=HeldOut,
   -g '!**/HeldOut/**', ':!**/HeldOut/**', -not -path, --exclude, zip -x) or a narrower path/glob keeps it out. A
   `$VAR`/`$(..)` inside a path under such a folder, `sh -c`/`eval` text and inline interpreter code are checked
   the same way. Paths outside the project (a copy) match by the held-out names in the path.
   Limits: a script file run by an interpreter, names assembled inside a program, `git diff/log/show` with no path
   (history), and tools that read the tree without a command (an MCP server) are not seen. The built-in loop also hides
   held-out files from list_dir and search (`excluder`). `redact_output` drops lines naming them from a result, but
   the hook bus's post_tool can only append notes, so it is not wired: the pre-tool refusal is the defence.
2. Acceptance: `async run_on_complete(app, sid)` runs the held-out tests (Unity EditMode through the Unity bridge
   with `held_out_test_filter`, or `held_out_command` from the user's config) and returns
   {status: pass|fail|error|skipped, summary, failures: [{name, message}], ...}. A failure shows the agent only test
   names and assertion messages (truncated), never test source.
3. `register_hooks(app)`: built-in loop pre_tool refusal and a pre_complete gate (`held_out`) that blocks on fail/error.

Config ([security]): held_out = true, held_out_globs = [...], held_out_test_filter = "HeldOut",
held_out_command = "" (shell, run in the project folder; overrides Unity), held_out_timeout_s = 900.
"""
from __future__ import annotations

import asyncio
import fnmatch
import glob as _glob
import logging
import os
import re
import shlex
import sys
import time
import tomllib
from pathlib import Path
from typing import Any, Callable

from .hookbus import HookEvent, HookResult, glob_match

log = logging.getLogger("gdw.held_out")

GATE_ID = "held_out"
DEFAULT_GLOBS = ("**/HeldOut/**", "**/Tests/HeldOut/**")
PROJECT_FILE = Path(".gamedevworkstation") / "held_out.toml"
REFUSAL = ("That path is a held-out acceptance test. GameDevWorkstation runs these itself when you say you're done "
           "and reports only the test names and assertion messages; you may not read, search, list or change them. "
           "Implement the behaviour the task describes.")
CONFIG_REFUSAL = "The held-out test settings (.gamedevworkstation/held_out.toml) are read-only for agents."
MAX_FAILURES, MAX_MESSAGE, MAX_NAME = 10, 200, 160

PATH_KEYS = {"file_path", "path", "paths", "notebook_path", "file", "files", "filename", "filepath", "directory", "dir",
             "folder", "cwd", "target", "destination", "dest", "source", "src", "dst", "old_path", "new_path",
             "from", "to", "glob", "include", "scene_path", "script_path", "asset_path", "asset"}
COMMAND_KEYS = {"command", "cmd", "script", "shell_command", "commands", "code", "args", "arguments"}
FILTER_KEYS = {"filter", "test_filter", "testfilter", "category", "assemblies", "test_name", "testname"}
TEXT_KEYS = {"content", "new_string", "old_string", "text", "query", "regex", "message", "prompt", "body", "old", "new"}
_READ_TOOL = re.compile(r"^(read|get|list|ls|view|search|glob|grep|find|stat|open|cat|tree|notebookread)", re.I)
_READ_CMDS = {"cat", "ls", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "find", "wc", "file", "stat",
              "tree", "diff", "cmp", "du", "bat", "nl", "od", "xxd", "strings", "realpath", "readlink", "pwd", "echo",
              "test", "[", "cd", "pushd"}
_INTERP = re.compile(r"^(python[\d.]*|pypy\d*|node|nodejs|ruby|perl|php|osascript|deno|bun|sh|bash|zsh|dash|ksh|fish|"
                     r"awk|gawk|lua|pwsh|powershell|swift|tclsh|expect|eval|xargs|exec|source|env|base64)$")
_CASE_FOLD = True  # held-out folders are matched case-insensitively on every platform: fail closed


def _fold(s: str) -> str:
    return s.lower() if _CASE_FOLD else s


# ----------------------------------------------------------------------------- config


def _security(app: Any) -> dict:
    sec = getattr(getattr(app, "config", None), "security", None)
    return sec if isinstance(sec, dict) else {}


def enabled(app: Any) -> bool:
    return bool(_security(app).get("held_out", True))


_PROJECT_CACHE: dict[str, tuple[float, dict]] = {}


def project_settings(folder: Path | str) -> dict:
    """The project's .gamedevworkstation/held_out.toml (cached by mtime); {} when absent. Unreadable or invalid:
    {"_broken": True}, which callers treat as 'everything under .gamedevworkstation is off limits for writes' only."""
    p = Path(folder) / PROJECT_FILE
    try:
        mt = p.stat().st_mtime
    except OSError:
        return {}
    hit = _PROJECT_CACHE.get(str(p))
    if hit and hit[0] == mt:
        return hit[1]
    try:
        data = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {"_broken": True}
    _PROJECT_CACHE[str(p)] = (mt, data)
    return data


def globs(app: Any, folder: Path | str | None = None, fold: bool = True) -> list[str]:
    cfg = _security(app).get("held_out_globs")
    base = [str(g) for g in cfg if isinstance(g, str) and g.strip()] if isinstance(cfg, list) else list(DEFAULT_GLOBS)
    extra = project_settings(folder).get("globs") if folder else None
    if isinstance(extra, list):
        base += [str(g) for g in extra if isinstance(g, str) and g.strip()]
    return [(_fold(g) if fold else g).replace("\\", "/") for g in dict.fromkeys(base)]


def _names(gl: list[str]) -> set[str]:
    """The folder (or file) name each glob is about: HeldOut for `**/Tests/HeldOut/**`. Used when a command can't
    be resolved and the best we can do is look for the name."""
    out = set()
    for g in gl:
        segs = [s for s in g.split("/") if s]
        while segs and segs[-1] == "**":
            segs.pop()
        if segs and not re.search(r"[*?\[]", segs[-1]):
            out.add(segs[-1])
    return out


# ----------------------------------------------------------------------------- path matching


class _Scope:
    """One folder's held-out rules, with the roots paths are made relative to."""

    def __init__(self, gl: list[str], roots: list[str]):
        self.gl = gl
        self.names = _names(gl)
        self.display = sorted(self.names)  # as spelled in the config (for messages)
        seen: dict[str, None] = {}
        for r in roots:
            for x in (os.path.abspath(r), os.path.realpath(r)):
                seen[x] = None
        self.roots = list(seen)

    def rel(self, p: str) -> list[str]:
        out = []
        for cand in dict.fromkeys([p, os.path.realpath(p)]):
            for r in self.roots:
                if cand == r or cand.startswith(r.rstrip(os.sep) + os.sep):
                    out.append(_fold(os.path.relpath(cand, r).replace(os.sep, "/")))
        if not out:  # a copy outside the project (cp -r Assets /tmp/x): match the held-out names in the whole path
            out = [_fold(c.replace(os.sep, "/").lstrip("/")) for c in dict.fromkeys([p, os.path.realpath(p)])]
        return out

    def held_str(self, p: str) -> bool:
        """`held` without touching the disk (for walks)."""
        p = os.path.abspath(p)
        rels = [_fold(os.path.relpath(p, r).replace(os.sep, "/")) for r in self.roots
                if p == r or p.startswith(r.rstrip(os.sep) + os.sep)]
        return any(self.held_rel(r) for r in rels or [_fold(p.replace(os.sep, "/").lstrip("/"))])

    def held_rel(self, rel: str) -> bool:
        probe = "" if rel == "." else rel
        return any(glob_match(probe, g) or glob_match(probe + "/x", g) for g in self.gl if probe)

    def held(self, p: str) -> bool:
        return any(self.held_rel(r) for r in self.rel(p))

    def is_config(self, p: str) -> bool:
        return any(r == _fold(PROJECT_FILE.as_posix()) for r in self.rel(p))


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


def _word_hit(sc: _Scope, value: str, cwds: list, write: bool) -> bool:
    """True when this path word (relative to any of `cwds`) is held out (or, for a write, the settings file)."""
    home = str(Path.home())
    v = value.replace("${HOME}", home).replace("$HOME", home)
    if v.startswith("file://"):
        v = v[7:]
    if v == "~" or v.startswith("~/"):
        v = home + v[1:]
    if not v or "\0" in v or "$" in v or "`" in v or len(v) > 2000:
        return False
    for c in (cwds or [None]):
        for w in _braces(v):
            p = w if os.path.isabs(w) else os.path.join(str(c or "."), w)
            p = re.sub(r"^/{2,}", "/", os.path.abspath(p))
            if re.search(r"[*?\[]", p):
                segs = p.split("/")
                k = next((n for n, x in enumerate(segs) if re.search(r"[*?\[]", x)), len(segs))
                for lead in {"/".join(segs[:k]) or "/", os.path.realpath("/".join(segs[:k]) or "/")}:
                    tail = segs[k:]
                    # a wildcard segment that could spell a held-out name: Hel*Out, ?eldOut, [H]eldOut
                    for seg in tail:
                        if re.search(r"[*?\[]", seg) and seg.strip("*") and any(
                                fnmatch.fnmatchcase(n, _fold(seg)) for n in sc.names):
                            return True
                    full = "/".join([lead.rstrip("/")] + tail)
                    try:
                        for m in _glob.glob(full, recursive=True)[:500]:
                            if sc.held(m) or (write and sc.is_config(m)):
                                return True
                    except (OSError, ValueError):
                        return True
                    if any(sc.held_rel(r) for r in sc.rel(re.sub(r"[*?\[][^/]*", "x", full))):
                        return True
            elif sc.held(p) or (write and sc.is_config(p)):
                return True
    return False


def _command_hit(sc: _Scope, cmd: str, cwd: str | None, _depth: int = 0) -> bool | str:
    """True when a shell command touches a held-out path (see the module doc for what is resolved)."""
    home = str(Path.home())
    folded = _fold(cmd)
    unresolved = bool(re.search(r"\$\(|`|\$['\"]|\$\{?(?!(?:HOME|PWD)\b)\w", cmd))
    if re.search(r"\\x[0-9a-fA-F]{2}|\\[0-7]{3}|\\u[0-9a-fA-F]{4}", cmd) and re.search(r"\$'", cmd):
        return True  # $'\x48eldOut' style spelling: can't be resolved, refuse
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
    cwds: list = [os.path.abspath(cwd)] if cwd else [None]
    interp = False
    for seg in segs:
        words = [t for t in seg if not re.fullmatch(r"[0-9]*[<>&]+[0-9]*", t)]
        i = 0
        while i < len(words) and re.match(r"^[A-Za-z_]\w*=", words[i]):
            i += 1
        w0 = os.path.basename(words[i]) if i < len(words) else ""
        redirect_out = any(">" in t and set(t) <= set("0123456789<>&") for t in seg)
        write = not (w0 in _READ_CMDS and not redirect_out)
        if any(_INTERP.match(os.path.basename(t)) for t in words[: i + 4]):
            interp = True
        args = words[i + 1:]
        if _depth < 3:
            if w0 in _SHELLS and (k := next((n for n, a in enumerate(args) if re.fullmatch(r"-[a-z]*c[a-z]*", a)), None)) is not None \
                    and k + 1 < len(args) and (r := _command_hit(sc, args[k + 1], str(cwds[0]) if cwds[0] else cwd, _depth + 1)):
                return r
            if w0 == "eval" and (r := _command_hit(sc, " ".join(args), str(cwds[0]) if cwds[0] else cwd, _depth + 1)):
                return r
        if w0 and _INTERP.match(w0) and w0 not in _SHELLS and (
                any(re.fullmatch(r"-[a-zA-Z]*[ceEpr]|--eval|--exec", a) for a in args) or "<<" in cmd) and \
                _inline_code_hit(sc, [cmd] if "<<" in cmd else args, cwds):
            return "tree"
        tree_hit, skip = _segment_tree_hit(sc, w0, args, cwds)
        if tree_hit:
            return "tree"
        for t in words[i:]:  # a path with a $VAR or $(..) in it, under a folder that contains held-out files
            if "/" in t and ("$" in t.replace("$HOME", "").replace("${HOME}", "") or "`" in t):
                dd = _dynamic_dirs(t, cwds, sc)
                if dd and any(_held_under(sc, d)[0] for d in dd):
                    return "tree"
        for t in words:
            if skip and any(t == e or (t.startswith("-") and t.endswith(e)) for e in skip):
                continue  # an exclusion pattern (--exclude-dir=HeldOut, -g '!HeldOut') names the folder to stay out of
            for piece in {t, t.split("=", 1)[1] if "=" in t else t}:
                if _word_hit(sc, piece, cwds, write):
                    return True
            if re.search(r"[\s()'\";]", t):  # code or a message: look at every word in it
                for piece in re.split(r"""[\s'"`(),;=]+""", t):
                    if piece and _word_hit(sc, piece, cwds, write):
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
                    for w in _braces(p):
                        new += [m for m in _glob.glob(w)[:50] if os.path.isdir(m)]
                    continue
                p = re.sub(r"^/{2,}", "/", os.path.abspath(p))
                new += [os.path.normpath(p), os.path.realpath(p)]
            cwds = list(dict.fromkeys(new)) or cwds
    if (unresolved or interp) and any(n in folded for n in sc.names):
        return True
    return False


# ----------------------------------------------------------------------------- recursive readers and copiers
#
# Naming the folder is not the only way to read it: `grep -r X Assets`, `rg X`, `cp -r Assets /tmp/x`, `tar`, `git archive`
# reach held-out files from an ANCESTOR. Allowlist rule: a recursive read/search/copy/archive whose root is an ancestor
# of (or equal to) a held-out file or folder is refused unless the command excludes it explicitly. Only projects that
# really have held-out files are affected: the root is walked once (cached) to find them.

REFUSAL_TREE = ("That command searches, lists or copies a folder that contains held-out acceptance tests ({names}), and "
                "you may not read them. Exclude them explicitly (grep --exclude-dir={ex}, rg -g '!**/{ex}/**', git grep "
                "-- ':!**/{ex}/**', find ... -not -path '*/{ex}/*', tar --exclude={ex}) or search a narrower path such as "
                "Assets/Scripts.")
_JUNK = {".git", "Library", "Temp", "Logs", "obj", "node_modules", "__pycache__", ".venv"}
_TREE_CACHE: dict = {}
_GREPS = {"grep", "egrep", "fgrep", "ugrep", "ug"}
_SEARCHERS = {"rg", "ag", "ack", "ack-grep", "sift", "pt", "fd", "fdfind", "tree"}
_COPIERS = {"cp", "mv", "rsync", "scp", "ditto", "ln", "install", "tar", "bsdtar", "gtar", "zip", "7z", "7za"}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_LETTERS = {"grep": "efmABCdD", "rg": "egtTmABCMjEr", "ag": "ABCGgmpQ", "ack": "ABCGgmQ", "fd": "EeSdocxXjt",
            "tree": "IPLo", "ls": "I", "cp": "t", "mv": "t", "rsync": "eTBfhM", "tar": "CfTXIzJ", "zip": "bnotyOpP",
            "install": "tgomS", "ln": "t", "diff": "xXIFLUC", "git": "eABCmO"}
_LONGS = {"--regexp", "--file", "--max-count", "--after-context", "--before-context", "--context", "--exclude",
          "--exclude-dir", "--include", "--exclude-from", "--label", "--directories", "--binary-files", "--devices",
          "--glob", "--iglob", "--type", "--type-not", "--max-depth", "--max-filesize", "--replace", "--ignore-file",
          "--threads", "--encoding", "--pre", "--sort", "--sortr", "--ignore", "--ignore-dir", "--output", "--prefix",
          "--format", "--target-directory", "--files-from", "--directory", "--rsh", "--max-results"}
_EXCL_PLAIN = {"--exclude-dir", "--exclude", "--ignore", "--ignore-dir", "-I", "-E", "--ignore-glob", "-X"}
_EXCL_NEG = {"-g", "--glob", "--iglob"}


def _opts(words: list[str], letters: str) -> tuple[list[str], list[tuple[str, str]], set[str]]:
    """(positionals, [(option, value)], flag letters) of a command's arguments."""
    pos: list[str] = []
    vals: list[tuple[str, str]] = []
    chars: set[str] = set()
    i, dd = 0, False
    while i < len(words):
        w = words[i]
        i += 1
        if dd or not w.startswith("-") or w == "-":
            pos.append(w)
        elif w == "--":
            dd = True
        elif w.startswith("--"):
            name, eq, val = w.partition("=")
            if not eq and name in _LONGS and i < len(words):
                val, i = words[i], i + 1
            vals.append((name, val))
        else:
            for j, ch in enumerate(w[1:], 1):
                chars.add(ch)
                if ch in letters:
                    val = w[j + 1:]
                    if not val and i < len(words):
                        val, i = words[i], i + 1
                    vals.append(("-" + ch, val))
                    break
            else:
                vals.append((w, ""))
    return pos, vals, chars


def _expand(value: str) -> str:
    home = str(Path.home())
    v = value.replace("${HOME}", home).replace("$HOME", home)
    if v.startswith("file://"):
        v = v[7:]
    return home + v[1:] if v == "~" or v.startswith("~/") else v


def _dirs_of(value: str, cwds: list) -> list[str]:
    """The existing directories a path word (braces, wildcards, `..`, symlinks) names, relative to any of `cwds`."""
    v = _expand(value)
    out: list[str] = []
    if not v or "\0" in v or len(v) > 2000:
        return out
    for c in (cwds or [None]):
        for w in _braces(v):
            p = w if os.path.isabs(w) else os.path.join(str(c or "."), w)
            p = re.sub(r"^/{2,}", "/", os.path.abspath(p))
            try:
                cands = _glob.glob(p)[:200] if re.search(r"[*?\[]", p) else [p]
            except (OSError, ValueError):
                cands = []
            for m in cands:
                if os.path.isdir(m):
                    out += [os.path.abspath(m), os.path.realpath(m)]
    return list(dict.fromkeys(out))


def _held_under(sc: _Scope, root: str, limit: int = 200_000) -> tuple[list[str], bool]:
    """(top-most held-out files/folders at or under `root`, walk-was-cut-short). Cached for a few seconds."""
    if not any(root == x or root.startswith(x + os.sep) or x.startswith(root + os.sep) for x in sc.roots):
        limit = 30_000  # somewhere else (a copy?): look, but don't spend long
    key = (root, tuple(sc.gl), tuple(sc.roots))
    hit = _TREE_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < 10:
        return hit[1]
    ents: list[str] = []
    n, over = 0, False
    if sc.held_str(root):
        ents.append(root)
    else:
        for dp, dn, fn in os.walk(root):
            keep = []
            for d in dn:
                q = os.path.join(dp, d)
                if sc.held_str(q):
                    ents.append(q)
                elif d not in _JUNK:
                    keep.append(d)
            dn[:] = keep
            ents += [os.path.join(dp, f) for f in fn if sc.held_str(os.path.join(dp, f))]
            n += len(dn) + len(fn)
            if n > limit:
                over = True
                break
    if len(_TREE_CACHE) > 200:
        _TREE_CACHE.clear()
    _TREE_CACHE[key] = (time.monotonic(), (ents, over))
    return ents, over


def _pat_hits(root: str, ent: str, pats: list[str]) -> bool:
    """Does an exclusion pattern (grep --exclude-dir, rg '!glob', pathspec magic, find -path, tar --exclude) cover `ent`,
    or one of its parent folders below `root`?"""
    rel = os.path.relpath(ent, root).replace(os.sep, "/")  # exclusions are case-sensitive in grep/rg/tar: so are we
    parts = [x for x in rel.split("/") if x and x != "."]
    for k in range(1, len(parts) + 1):
        sub = "/".join(parts[:k])
        for p in pats:
            p = re.sub(r"^:(?:\(exclude[^)]*\)|[!^])", "", p.strip()).strip().replace("\\", "/")
            p = p.lstrip("!")
            for q in {p, p.rstrip("/"), re.sub(r"/\*{1,2}$", "", p), p[2:] if p.startswith("./") else p}:
                if q and any(fnmatch.fnmatchcase(c, q) for c in (parts[k - 1], sub, sub + "/", "./" + sub, "./" + sub + "/x",
                                                                 "/" + sub, sub + "/x", os.path.join(root, sub) + "/x")):
                    return True
                if q and ("/" in q) and (glob_match(sub + "/x", q) or glob_match(sub, q)):
                    return True
    return False


def _reaches(root: str, ent: str, pos: list[str]) -> bool:
    """With positive globs (rg -g, Grep glob, Glob pattern, grep --include): can they match a file at `ent`?"""
    if not pos:
        return True
    files = [ent]
    if os.path.isdir(ent):
        files = []
        for dp, _dn, fn in os.walk(ent):
            files += [os.path.join(dp, f) for f in fn]
            if len(files) > 300:
                break
    for f in files:
        rel = os.path.relpath(f, root).replace(os.sep, "/")
        for g in pos:
            if glob_match(rel, g) or fnmatch.fnmatchcase(rel.rsplit("/", 1)[-1], g):
                return True
    return False


def _tree_refusal(sc: _Scope, roots: list[str], excl: list[str], pos: list[str] | None = None) -> bool:
    """True when any root directory contains a held-out entry that the exclusions and positive globs don't rule out."""
    for r in roots:
        ents, over = _held_under(sc, r)
        if over and any(r == x or x.startswith(r + os.sep) or r.startswith(x + os.sep) for x in sc.roots):
            return True  # too big to tell: fail closed
        if any(not _pat_hits(r, e, excl) and _reaches(r, e, pos or []) for e in ents):
            return True
    return False


def _tree_text(sc: _Scope) -> str:
    names = sc.display
    return REFUSAL_TREE.format(names=", ".join(names) or "held out", ex=(names or ["HeldOut"])[0])


def _dynamic_dirs(value: str, cwds: list, sc: _Scope) -> list[str] | None:
    """For a path word with $VAR/`..`/$(..) in it: the existing directories of its literal part, as roots. A word that
    is nothing but a variable returns None (unknown root)."""
    v = _expand(value).replace("${PWD}", "$PWD")
    if "$PWD" in v and cwds and cwds[0]:
        v = v.replace("$PWD", str(cwds[0]))
    if "$" not in v and "`" not in v:
        return _dirs_of(v, cwds)
    segs = v.split("/")
    k = next(n for n, x in enumerate(segs) if "$" in x or "`" in x)
    prefix = "/".join(segs[:k])
    if k == 0 and "/" in v:  # $ROOT/Assets/x: the variable is probably the project or cwd: use the literal tail
        tail = "/".join(x for x in segs[1:] if "$" not in x and "`" not in x)
        return [d for c in list(sc.roots) + [c for c in cwds if c] for d in _dirs_of(tail or ".", [c])]
    if k == 0:
        return None
    return _dirs_of(prefix or "/", cwds)


def _find_parse(args: list[str]) -> tuple[list[str], list[str]]:
    roots: list[str] = []
    for a in args:
        if a.startswith(("-", "!", "(")):
            break
        roots.append(a)
    excl: list[str] = []
    negated = any(a in ("!", "-not", "-prune") for a in args)
    for n, a in enumerate(args[:-1]):
        if negated and a in ("-path", "-ipath", "-wholename", "-name", "-iname", "-regex"):
            excl.append(args[n + 1])
    return roots or ["."], excl


def _segment_tree_hit(sc: _Scope, w0: str, args: list[str], cwds: list) -> tuple[bool, set[str]]:
    """The recursive-reader / copier rules for one simple command (w0 = its basename, args = the words after it).
    Returns (refuse, the exclusion patterns it names): those words are not paths to read."""
    roots_w: list[str] = []
    excl: list[str] = []
    pos_globs: list[str] = []
    sub = ""
    letters = _LETTERS.get("grep" if w0 in _GREPS else w0, "")
    project = bool(sc.roots)
    if w0 == "git":
        k = 0
        while k < len(args) and args[k].startswith("-"):
            if args[k] == "-C" and k + 1 < len(args):
                cwds = [os.path.join(str(c or "."), args[k + 1]) for c in cwds]
            k += 2 if args[k] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1
        sub, args = (args[k] if k < len(args) else ""), args[k + 1:]
        if sub in ("bundle", "clone") or (sub == "worktree" and args[:1] == ["add"]):
            src = [x for x in args if not x.startswith("-")][:1]
            if sub == "clone" and not (src and os.path.isdir(os.path.join(str(cwds[0] or "."), _expand(src[0])))):
                return False, set()  # cloning a remote
            return any(_held_under(sc, r)[0] for r in sc.roots), set()  # whole repository, history included
        if sub not in ("grep", "archive", "diff", "log", "show", "blame", "format-patch"):
            return False, set()
        pos, vals, chars = _opts(args, "o" if sub == "archive" else _LETTERS["git"])
        if sub == "grep":
            paths = pos if any(n in ("-e", "-f") for n, _ in vals) else pos[1:]
        elif sub == "archive":
            paths = pos[1:]
        else:
            paths = [x for x in pos if os.path.isdir(os.path.join(str(cwds[0] or "."), x.split(":")[-1].lstrip("^!")))]
            if not paths:
                return False, set()
        excl = [x for x in paths if x.startswith(":")]
        roots_w = [x for x in paths if not x.startswith(":")] or ([] if sub not in ("grep", "archive") else ["."])
    elif w0 in _GREPS:
        pos, vals, chars = _opts(args, letters)
        if not (chars & {"r", "R"} or any(n in ("--recursive", "--dereference-recursive") for n, _ in vals)
                or any(n == "-d" and v == "recurse" for n, v in vals)
                or any(n == "--directories" and v == "recurse" for n, v in vals)):
            return False, set()
        roots_w = (pos if any(n in ("-e", "-f", "--regexp", "--file") for n, _ in vals) else pos[1:]) or ["."]
        excl = [v for n, v in vals if n in _EXCL_PLAIN]
        pos_globs = [v for n, v in vals if n == "--include"]
    elif w0 in _SEARCHERS:
        pos, vals, chars = _opts(args, letters)
        if w0 in ("fd", "fdfind", "tree"):
            roots_w = (pos[1:] if w0 != "tree" else pos) or ["."]
        elif w0 == "rg" and any(n == "--files" for n, _ in vals):
            roots_w = pos or ["."]
        else:
            roots_w = (pos if any(n in ("-e", "-f", "--regexp", "--file") for n, _ in vals) else pos[1:]) or ["."]
        excl = [v for n, v in vals if n in _EXCL_NEG and v.startswith("!")] + [v for n, v in vals if n in _EXCL_PLAIN]
        pos_globs = [v for n, v in vals if n in _EXCL_NEG and not v.startswith("!")]
        if w0 == "tree":
            excl = [x for e in excl for x in e.split("|")]
    elif w0 == "ls" or w0 == "diff":
        pos, vals, chars = _opts(args, _LETTERS[w0])
        if not (("R" in chars or any(n == "--recursive" for n, _ in vals)) if w0 == "ls" else ("r" in chars or any(
                n == "--recursive" for n, _ in vals))):
            return False, set()
        roots_w = pos or ["."]
        excl = [v for n, v in vals if n in _EXCL_PLAIN or n in ("--ignore", "-x", "--exclude")]
    elif w0 == "find":
        roots_w, excl = _find_parse(args)
    elif w0 == "mdfind":
        roots_w = [args[n + 1] for n, a in enumerate(args[:-1]) if a == "-onlyin"] or sorted(sc.roots)
    elif w0 in _COPIERS:
        zipish = w0 in ("zip", "7z", "7za")
        if zipish:  # zip out.zip Assets -x '*/HeldOut/*' ; 7z a out Assets -xr!HeldOut
            x_at = next((n for n, a in enumerate(args) if a in ("-x", "-xi")), None)
            if x_at is not None:
                excl = [a for a in args[x_at + 1:] if not a.startswith("-")]
                args = args[:x_at] + [a for a in args[x_at + 1:] if a.startswith("-")]
            excl += [m.group(1) for a in args if (m := re.match(r"^-xr?!(.+)", a))]
        pos, vals, chars = _opts(args, _LETTERS.get(w0, ""))
        excl += [v for n, v in vals if n in ("--exclude", "--exclude-dir")]
        tgt = [v for n, v in vals if n in ("-t", "--target-directory")]
        if w0 in ("tar", "bsdtar", "gtar"):
            if not ("c" in chars or "r" in chars or "u" in chars or (pos and re.fullmatch(r"[cru][a-zA-Z]*", pos[0]))):
                return False, set()  # extracting or listing: the held-out files aren't read from the working tree
            cdir = [v for n, v in vals if n == "-C"]
            if cdir:
                cwds = [os.path.join(str(c or "."), cdir[0]) for c in cwds]
                pos = pos or ["."]
            roots_w = pos
        elif w0 in ("cp", "mv", "rsync", "scp", "ditto", "install"):
            roots_w = pos if tgt else pos[:-1]
        elif w0 == "ln":
            roots_w = pos if len(pos) < 2 else pos[:-1]
        else:
            roots_w = pos
    else:
        return False, set()
    roots: list[str] = []
    for w in roots_w:
        if "$" in w.replace("$HOME", "").replace("${HOME}", "") or "`" in w:
            d = _dynamic_dirs(w, cwds, sc)
            if d is None:  # the root is a bare variable: can't tell what it is
                if any(_held_under(sc, r)[0] for r in sc.roots):
                    return True, set(excl)
                continue
            roots += d
        else:
            roots += _dirs_of(w, cwds)
    return _tree_refusal(sc, roots, excl, pos_globs), set(excl)


def _inline_code_hit(sc: _Scope, words: list[str], cwds: list) -> bool:
    """An interpreter running inline code (`python -c`, `node -e`, heredoc) that names a folder containing held-out files
    (`.`, `Assets`): it could walk it. We can't read the code, so refuse unless the folder isn't an ancestor."""
    for t in words:
        for piece in re.split(r"""[\s'"`(),;=:\[\]{}]+""", t):
            if not piece or "$" in piece:
                continue
            if piece in (".", "..", "./", "../", "~", "/") or "/" in piece or re.fullmatch(r"\w[\w.-]*", piece):
                if any(_held_under(sc, d)[0] for d in _dirs_of(piece, cwds)):
                    return True
    return False


# ----------------------------------------------------------------------------- tool calls


def _folder_of(app: Any, sid: str, cwd: Path | str | None) -> list[str]:
    roots: list[str] = []
    try:
        f = (app.store.get(sid) or {}).get("folder")
        if f:
            roots.append(str(f))
    except Exception:  # noqa: BLE001
        pass
    if cwd:
        roots.append(str(cwd))
    return roots


def scope(app: Any, sid: str, cwd: Path | str | None = None) -> _Scope | None:
    roots = _folder_of(app, sid, cwd)
    if not roots or not enabled(app):
        return None
    gl: list[str] = []
    raw: list[str] = []
    for r in roots:
        gl += globs(app, r)
        raw += globs(app, r, fold=False)
    sc = _Scope(list(dict.fromkeys(gl)), roots)
    sc.display = sorted(_names(list(dict.fromkeys(raw))))
    return sc


def _search_tool_hit(sc: _Scope, is_glob: bool, inp: dict, cwd0: str | None) -> bool:
    """Claude Code's Grep/Glob tools search the tree themselves: refuse a search whose root (path, else the working
    folder) is an ancestor of held-out files, unless the glob keeps them out (`!**/HeldOut/**`, or a positive glob that
    can't match any of their files)."""
    p = inp.get("path") if isinstance(inp.get("path"), str) and inp.get("path") else None
    roots = _dirs_of(p, [cwd0]) if p else _dirs_of(".", [cwd0])
    g = inp.get("pattern") if is_glob else inp.get("glob")
    g = g if isinstance(g, str) else ""
    parts = [x for x in re.split(r"[\s,]+", g) if x] if g else []
    excl = [x[1:] for x in parts if x.startswith("!")]
    pos = [x for x in parts if not x.startswith("!")]
    return _tree_refusal(sc, roots, excl, pos)


def pre_tool_reason(app: Any, sid: str, name: str, inp: dict | None, cwd: Path | str | None = None) -> str | None:
    """A refusal text when this tool call names a held-out path (or writes the held-out settings), else None.
    Fails closed: an error while checking refuses."""
    if not isinstance(inp, dict):
        return None
    sc = scope(app, sid, cwd)
    if sc is None:
        return None
    try:
        low = name.lower()
        short = low.rsplit("__", 1)[-1]
        glob_tool = short in ("glob", "globtool")
        write = not _READ_TOOL.match(short)
        cwd0 = os.path.abspath(str(cwd)) if cwd else (sc.roots[0] if sc.roots else None)
        cwds = [cwd0]
        base = inp.get("path") if isinstance(inp.get("path"), str) else None
        if base and (glob_tool or short in ("grep", "greptool")):  # patterns are relative to `path`
            b = os.path.expanduser(base)
            b = b if os.path.isabs(b) else os.path.join(cwd0 or ".", b)
            cwds = list(dict.fromkeys([os.path.normpath(b), os.path.realpath(b)]))

        if short in ("grep", "greptool", "glob", "globtool") and _search_tool_hit(sc, short.startswith("glob"), inp, cwd0):
            return _tree_text(sc)

        def walk(v: Any, key: str = "") -> str | None:
            if isinstance(v, dict):
                for k, x in v.items():
                    if r := walk(x, str(k).lower()):
                        return r
                return None
            if isinstance(v, (list, tuple)):
                for x in v:
                    if r := walk(x, key):
                        return r
                return None
            if not isinstance(v, str):
                return None
            if key in COMMAND_KEYS:
                r = _command_hit(sc, v, cwd0)
                return _tree_text(sc) if r == "tree" else REFUSAL if r else None
            if key in FILTER_KEYS:
                return REFUSAL if any(n in _fold(v) for n in sc.names) else None
            if key == "glob" and v.startswith("!") and short in ("grep", "greptool"):
                return None  # an exclusion (checked with the search root above)
            if key in ("pattern", "glob", "include") and (glob_tool or key != "pattern"):
                return REFUSAL if _word_hit(sc, v, cwds, write) else (CONFIG_REFUSAL if write and sc.is_config(v) else None)
            if key in PATH_KEYS or (key not in TEXT_KEYS and len(v) < 1024 and "\n" not in v and (
                    "/" in v or v.startswith(("~", "file://", "$HOME")))):
                if _word_hit(sc, v, [cwd0], False):
                    return REFUSAL
                if write and _word_hit(sc, v, [cwd0], True):
                    return CONFIG_REFUSAL
            return None

        return walk(inp)
    except Exception:  # noqa: BLE001 - fail closed
        log.warning("held_out: check failed", exc_info=True)
        return REFUSAL


def excluder(app: Any, folder: Path | str | None) -> Callable[[Path | str], bool]:
    """`is_held(path)` for the built-in tools to skip held-out files in listings and searches."""
    if not folder or not enabled(app):
        return lambda _p: False
    sc = _Scope(globs(app, folder), [str(folder)])
    return lambda p: sc.held(os.path.abspath(str(p)))


def redact_output(app: Any, sid: str, text: str, cwd: Path | str | None = None) -> str:
    """Drop lines that name a held-out folder from a tool result (grep/find/ls output of a harness that searches the
    tree itself). A line is dropped when it contains a held-out folder name or a path word that resolves into one."""
    sc = scope(app, sid, cwd)
    if sc is None or not text:
        return text
    base = os.path.abspath(str(cwd)) if cwd else sc.roots[0]
    keep, dropped = [], 0
    for line in text.splitlines():
        low = _fold(line)
        if any(n in low for n in sc.names) or any(
                _word_hit(sc, w, [base], False) for w in re.split(r"[\s:]+", line) if "/" in w):
            dropped += 1
        else:
            keep.append(line)
    return "\n".join(keep) + (f"\n[{dropped} line(s) naming held-out tests removed]" if dropped else "")


# ----------------------------------------------------------------------------- acceptance run


def _clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", str(s)).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def failures_from_nunit(xml_path: Path | str) -> list[dict]:
    """[{name, message}] for the failed cases of an NUnit 3 results file: names and the assertion message only
    (no stack trace, no source)."""
    import xml.etree.ElementTree as ET

    p = Path(xml_path)
    if p.stat().st_size > 20 * 1024 * 1024:
        return []
    out = []
    for tc in ET.parse(p).getroot().iter("test-case"):
        if (tc.get("result") or "") != "Failed":
            continue
        msg = tc.find("./failure/message")
        out.append({"name": _clip(tc.get("fullname") or tc.get("name") or "?", MAX_NAME),
                    "message": _clip((msg.text or "") if msg is not None else "", MAX_MESSAGE)})
    return out


_FAIL_LINE = re.compile(r"^(?:FAILED|FAIL:|FAIL|not ok \d+ -?)\s+(?P<name>\S+)(?:\s+[-:]\s*(?P<msg>.*))?$")


def failures_from_output(text: str) -> list[dict]:
    """The failing test names (and short messages) a test command printed: pytest `-rf`, `FAIL: name`, TAP."""
    out = []
    for line in text.splitlines():
        m = _FAIL_LINE.match(line.strip())
        if m:
            out.append({"name": _clip(m["name"], MAX_NAME), "message": _clip(m["msg"] or "", MAX_MESSAGE)})
    return out


async def _run_command(command: str, folder: Path, timeout: float) -> tuple[int | None, str]:
    p = await asyncio.create_subprocess_shell(command, cwd=str(folder), stdin=asyncio.subprocess.DEVNULL,
                                              stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                              start_new_session=sys.platform != "win32")
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout)
        return p.returncode, out.decode("utf-8", "replace")
    except asyncio.TimeoutError:
        try:
            p.kill()
        except ProcessLookupError:
            pass
        return None, ""


def _result(status: str, summary: str, source: str = "", failures: list[dict] | None = None, **extra: Any) -> dict:
    return {"status": status, "summary": summary, "source": source,
            "failures": (failures or [])[:MAX_FAILURES], **extra}


def has_held_out(folder: Path | str, gl: list[str], limit: int = 20000) -> bool:
    """Is there at least one held-out file under the folder? (bounded walk, skipping Library/.git/...)"""
    sc = _Scope(gl, [str(folder)])
    n = 0
    for dp, dn, fn in os.walk(folder):
        dn[:] = [d for d in dn if d not in (".git", "Library", "Temp", "Logs", "obj", "node_modules", "__pycache__", ".venv")]
        for f in fn + dn:
            n += 1
            if n > limit:
                return True  # too big to tell: assume yes (fail closed)
            if sc.held(os.path.join(dp, f)):
                return True
    return False


async def run_on_complete(app: Any, sid: str) -> dict:
    """Run the held-out tests for this session's project. Never raises."""
    try:
        if not enabled(app):
            return _result("skipped", "held-out tests are turned off")
        sess = app.store.get(sid) or {}
        folder = sess.get("folder")
        if not folder or not Path(folder).is_dir():
            return _result("skipped", "the session has no project folder")
        sec = _security(app)
        gl = globs(app, folder)
        command = str(sec.get("held_out_command") or "").strip()
        present = await asyncio.to_thread(has_held_out, folder, gl)
        if not present and not command:
            return _result("skipped", "no held-out tests in this project")
        timeout = float(sec.get("held_out_timeout_s") or 900)
        if command:
            code, out = await _run_command(command, Path(folder), timeout)
            if code is None:
                return _result("error", f"the held-out test command timed out after {timeout:g}s", "command")
            fails = failures_from_output(out)
            if code == 0:
                return _result("pass", "held-out tests passed", "command", exit=0)
            return _result("fail", f"held-out tests failed (exit {code}, {len(fails)} named)", "command", fails, exit=code)
        from .unity_bridge import get_bridge, is_unity_project

        if not is_unity_project(folder):
            return _result("skipped", "no held_out_command is configured and this is not a Unity project")
        filt = str(project_settings(folder).get("filter") or sec.get("held_out_test_filter") or "HeldOut")
        r = await get_bridge(app).run_tests(sess, "editmode", test_filter=filt, source="held_out")
        ev = r.evidence or {}
        fails: list[dict] = []
        xml = ev.get("xml")
        try:
            if xml and Path(str(xml)).is_file():
                fails = await asyncio.to_thread(failures_from_nunit, str(xml))
        except Exception:  # noqa: BLE001 - names only is fine
            log.warning("held_out: could not read the results file", exc_info=True)
        if not fails:
            msgs = ev.get("failed_messages") or {}
            fails = [{"name": _clip(n, MAX_NAME), "message": _clip(msgs.get(n, ""), MAX_MESSAGE)}
                     for n in (ev.get("failed_names") or [])]
        counts = {k: ev.get(k) for k in ("total", "passed", "failed")}
        if r.status == "pass":
            if int(ev.get("total") if ev.get("total") is not None else 1) <= 0:  # nothing ran: not a pass
                return _result("error", "the held-out filter matched no tests", "unity", **counts)
            return _result("pass", f"held-out tests passed ({ev.get('passed') or ev.get('total') or 'all'})", "unity", **counts)
        if r.status == "fail":
            return _result("fail", f"held-out tests failed ({ev.get('failed') or len(fails)} of {ev.get('total') or '?'})",
                           "unity", fails, **counts)
        return _result("error", f"the held-out tests could not run: {_clip(r.summary, 200)}", "unity")
    except Exception as e:  # noqa: BLE001 - fail closed
        log.warning("held_out: run failed", exc_info=True)
        return _result("error", f"the held-out tests could not run: {_clip(repr(e), 200)}")


def block_text(res: dict) -> str:
    lines = [f"- {f['name']}" + (f": {f['message']}" if f.get("message") else "") for f in res.get("failures") or []]
    if res["status"] == "fail":
        return ("Held-out acceptance tests failed: " + res["summary"] + ".\nYou cannot see these tests. Fix the "
                "behaviour the task asks for (do not look for the tests or change any test).\n" + "\n".join(lines))
    return ("GameDevWorkstation could not run the held-out acceptance tests: " + res["summary"] +
            ". Tell the user; do not try to find or run them yourself.")


# ----------------------------------------------------------------------------- built-in loop hooks


async def hook_pre_tool(ev: HookEvent) -> HookResult | None:
    why = pre_tool_reason(ev.ctx.app, ev.session_id, ev.tool or "", ev.args, ev.ctx.folder)
    return HookResult(action="block", reason=why, gate=GATE_ID, status="fail") if why else None


async def hook_pre_complete(ev: HookEvent) -> HookResult | None:
    app, sid = ev.ctx.app, ev.session_id
    if not enabled(app) or ev.ctx.folder is None:
        return None
    if ev.turn is not None and not await asyncio.to_thread(ev.turn.changed_files):
        return None  # nothing changed this turn: the last answer still stands
    res = await run_on_complete(app, sid)
    if res["status"] == "skipped":
        return HookResult(action="allow", gate=GATE_ID, status="skipped", evidence=[res])
    try:
        from .guardrails import notice

        notice(app, sid, "held_out", ("Held-out tests: " if res["status"] != "pass" else "Held-out tests passed. ")
               + (res["summary"] if res["status"] != "pass" else ""), result=res)
    except Exception:  # noqa: BLE001
        pass
    if res["status"] == "pass":
        return HookResult(action="allow", gate=GATE_ID, status="pass", evidence=[res])
    return HookResult(action="block", gate=GATE_ID, status="fail", reason=block_text(res), evidence=[res],
                      max_retries=2 if res["status"] == "fail" else 1)


def register_hooks(app: Any) -> None:
    """Wire the built-in loop: call once at startup, after app.hooks exists."""
    app.hooks.register("pre_tool", "held_out", hook_pre_tool, order=-50, fail="closed")
    app.hooks.register("pre_complete", "held_out", hook_pre_complete, order=70)
