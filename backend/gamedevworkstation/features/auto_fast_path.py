"""Deterministic fast path for Auto mode: provably safe commands never need a card or a model call.

`fast_path_reason(command, cwd)` returns a short reason ("in-project edit", ...) when the whole command is
PROVABLY one of the forms below, and None otherwise (None means: ask the classifier / show the card). The
allowed set is deliberately NARROW: only what simple rules can prove. Two independent reviews kept finding
bypasses in a wider set, so everything else defers to the classifier.

ALLOWED (each as the WHOLE command: at most one leading `cd <literal in-project dir>` and simple `&&` / `;` /
newline chains of allowed segments; `|` only between read-only segments; rule 4 must stand alone):
  1. Read-only inspection with strict flag allowlists: ls cat head tail wc grep stat du df diff file find (no
     -exec/-delete/-fprint*/-ok) rg sort uniq date xxd sed (no -i), plus inert output-only tools (echo, cut, tr,
     jq, ...). An unknown flag means None; long options only count with their exact spelling. Every path they
     name stays inside the project (no `..`, no absolute paths elsewhere, no symlinks out) and isn't a secret
     file; recursive reads (grep -r, rg, find) skip the fast path when the tree holds one.
  2. Read-only git: status, diff, log, show, branch (list only), rev-parse, ls-files, with exact flag allowlists
     (no unique-prefix abbreviations; no -c/-C/--git-dir/--work-tree/--exec-path; no pager, external-diff or
     textconv flags; only `--no-pager` / `--no-optional-locks` before the subcommand). NOT allowed: add, commit,
     checkout, switch, restore, stash, branch create/delete, merge, rebase, reset, tag, notes, grep, ... (hooks,
     filters, repo-wide effects, working-tree rewrites).
  3. Simple in-project file writes: `cat > F <<'EOF' ... EOF`, `cat >> F`, `echo/printf '...' > F` (printf
     without -v), `tee [-a] F` with a quoted heredoc, `mkdir [-p] D`, `touch F`, `sed -i[ ''] '<safe s///>' F...`.
     Every target resolves inside the project, goes through NO symlink at any path component, has no `..`, and
     is not inside .git.
  4. `cp` / `mv` as the ONLY segment (apart from a leading cd), with no flags except -n -f -v, source and
     destination inside the project, neither being or containing a symlink, destination not inside .git. (Being
     alone closes the cross-segment symlink TOCTOU: `mv d e; echo x > e/link/f`.)
  5. The real Unity editor binary (a path inside a Unity install) with -batchmode on THIS project (-projectPath)
     for compile / -runTests only (never -executeMethod, -importPackage, -buildTarget ...), and -logFile /
     -testResults only under <project>/Logs/ or <project>/Temp/ (or `-logFile -`).
  6. GDW's headless-ops `unity.sh` by absolute path in GDW's built-in skills dir, `compile` / `test` only, with
     `--project` = this project and `--log` / `--results` absent or under <project>/Logs/ or <project>/Temp/.

NEVER fast-pathed (always None): python/node/ruby/perl/bash/sh/zsh in any form (including heredoc scripts),
shell control constructs and assignments (for/while/if/case/function, `VAR=x`, printf -v, read, export/set/unset/
declare/alias/source/eval/exec/trap), chmod (setuid/exec bits enable later execution), bare redirections
(`> f`, `< f`), here-strings, input redirects, scripts, build/test runners, network, deletes, sudo.

Why python is not fast-pathed: it needs an AST "proof" that a script only touches in-project files, but Python
can reach arbitrary code through dozens of routes (aliased imports, sys.modules, os.path.join with an absolute
second part, match captures, argparse FileType, ...). Each review found another one; the proof can't be made
simple, so a python heredoc now costs one classifier call like any other script.

The command is tokenised by a small shell-aware lexer (not regexes over lines). Rejected outright: backslashes,
backticks, `$(`, `${`, `$'`, process substitution, subshells/groups, `&`, comments, braces, quotes spanning
lines, unbalanced quotes, heredocs other than `<<[-]WORD` with a body on following lines, control characters,
any word with an expansion (`$x`, `~`). When in doubt the answer is None: a false "unsafe" costs one classifier
call, a false "safe" is a security hole. It never raises. always_ask_reason cases are refused here too."""
from __future__ import annotations

import glob as _glob
import os
import re

# --- shell side -----------------------------------------------------------------------------------

# no flag of these can write a file or run code, so any flags are fine (echo/printf are handled separately)
_INERT = {
    "pwd", "true", "false", ":", "test", "[", "cmp", "cut", "tr", "basename", "dirname", "realpath", "readlink",
    "which", "uname", "whoami", "sleep", "nl", "column", "comm", "paste", "fold", "rev", "expand", "type",
    "sw_vers", "id", "seq", "od", "hexdump", "shasum", "md5", "md5sum", "sha256sum", "jq",
}
_UNITY_FLAGS = {"-batchmode", "-nographics", "-quit", "-projectpath", "-runtests", "-testplatform", "-testresults",
                "-testfilter", "-testcategory", "-assemblynames", "-logfile", "-silent-crashes",
                "-accept-apiupdate", "-disable-assembly-updater", "-nopopupwindow", "-stacktracelogtype"}
_UNITY_VALUE_FLAGS = {"-projectpath", "-testresults", "-logfile", "-testplatform", "-testfilter", "-testcategory",
                      "-assemblynames", "-stacktracelogtype"}
_UNITY_BIN_RE = re.compile(
    r"/Applications/Unity/Hub/Editor/[^/]+/Unity\.app/Contents/MacOS/Unity"
    r"|/Applications/Unity/Unity\.app/Contents/MacOS/Unity"
    r"|[A-Za-z]:/Program Files/Unity/Hub/Editor/[^/]+/Editor/Unity\.exe"
    r"|[A-Za-z]:/Program Files/Unity/Editor/Unity\.exe", re.I)
_SYS_BIN_DIRS = {"/usr/bin", "/bin", "/usr/local/bin", "/opt/homebrew/bin"}
_ASSIGN_RE = re.compile(r"[A-Za-z_]\w*(\[[^\]]*\])?\+?=")
_GLOB_CH = "*?["
_SUFFIX_RE = re.compile(r"[A-Za-z0-9_.~-]*")
# zsh clobber-override forms `>!` `>>!` `&>!` `&>>!` must be listed before their non-`!` prefixes (the lexer picks
# the first op that matches at a position), so the `!` is part of the operator and not demoted to a word.
_OPS = ["&>>!", "&>>", "&>!", "<<<", "<<-", "&>", "&&", "||", "|&", ";;", ";&", ">>!", ">>", ">|", ">!", ">&", "<&",
        "<>", "<<", ";", "&", "|", "<", ">", "(", ")"]
_REDIRECT_OPS = {">", ">>", ">|", ">!", ">>!", "&>", "&>>", "&>!", "&>>!", "<>", ">&", "<&", "<", "<<<", "<<", "<<-"}
_SEP_OPS = {";", "&&", "||", "|", "\n"}
_OK_SEPS = {";", "&&", "|", "\n"}  # `||` is never fast-pathed
_MAX_TREE = 5000  # entries examined when proving a directory holds no symlink


class _Reject(Exception):
    pass


class W(str):
    """A shell word. exp: contains an unquoted/double-quoted expansion ($name, leading ~ or =)."""
    exp = False
    quoted = False


class O(str):
    """A shell operator."""


class H:
    """A heredoc attached to the previous `<<`."""
    def __init__(self, delim: str, quoted: bool, dash: bool):
        self.delim, self.quoted, self.dash, self.body = delim, quoted, dash, ""


def _mkword(buf: list[str], exp: bool, quoted: bool) -> W:
    w = W("".join(buf))
    w.exp, w.quoted = exp, quoted
    return w


def _read_heredocs(cmd: str, i: int, pend: list[H]) -> int:
    """Consume the bodies of pending heredocs starting at cmd[i] (just after the newline). -> new index."""
    for h in pend:
        lines: list[str] = []
        while True:
            if i > len(cmd):
                raise _Reject("unterminated heredoc")
            j = cmd.find("\n", i)
            line = cmd[i:] if j < 0 else cmd[i:j]
            i = len(cmd) + 1 if j < 0 else j + 1
            if (line.lstrip("\t") if h.dash else line) == h.delim:
                break
            if j < 0:
                raise _Reject("unterminated heredoc")
            lines.append(line)
        h.body = "\n".join(lines)
    return min(i, len(cmd))


def _lex(cmd: str) -> list:
    """Tokenise into W / O / H items. Raises _Reject on anything not provably plain."""
    if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", cmd):
        raise _Reject("control character")
    n = len(cmd)
    i = 0
    toks: list = []
    pend: list[H] = []
    buf: list[str] = []
    has = exp = quoted = False

    def flush() -> None:
        nonlocal buf, has, exp, quoted
        if has:
            toks.append(_mkword(buf, exp, quoted))
        buf, has, exp, quoted = [], False, False, False

    while i < n:
        c = cmd[i]
        if c in " \t":
            flush()
            i += 1
        elif c == "\n":
            flush()
            toks.append(O("\n"))
            i += 1
            if pend:
                i = _read_heredocs(cmd, i, pend)
                pend = []
        elif c == "#":
            if not has:
                raise _Reject("comment")
            buf.append(c)
            i += 1
        elif c in "\\`{}":
            raise _Reject("forbidden character")
        elif c == "'":
            j = cmd.find("'", i + 1)
            if j < 0 or "\n" in cmd[i + 1:j]:
                raise _Reject("quote")
            buf.append(cmd[i + 1:j])
            has = quoted = True
            i = j + 1
        elif c == '"':
            j = i + 1
            while True:
                if j >= n or cmd[j] in "\n\\`":
                    raise _Reject("double quote")
                d = cmd[j]
                if d == '"':
                    break
                if d == "$":
                    nx = cmd[j + 1] if j + 1 < n else ""
                    if nx in ("(", "{", "["):
                        raise _Reject("expansion")
                    # `~=^+` after `$` are zsh parameter-expansion flags ($~var glob, $=var word-split, $^var,
                    # $+var): the word still expands, so it must be treated as an expansion, not a literal.
                    if nx and (nx.isalnum() or nx in "_?$!@*#-~=^+"):
                        exp = True
                buf.append(d)
                j += 1
            has = quoted = True
            i = j + 1
        elif c == "$":
            nx = cmd[i + 1] if i + 1 < n else ""
            if nx in ("(", "{", "[", "'", '"'):
                raise _Reject("expansion")
            if nx and (nx.isalnum() or nx in "_?$!@*#-~=^+"):  # incl. zsh $~ $= $^ $+ expansion flags
                exp = True
            buf.append(c)
            has = True
            i += 1
        elif c in "~=" and not has:
            exp = True  # tilde / zsh `=cmd` expansion at word start
            buf.append(c)
            has = True
            i += 1
        elif c in ";&|<>()":
            if c in "<>" and i + 1 < n and cmd[i + 1] == "(":
                raise _Reject("process substitution")
            op = next(o for o in _OPS if cmd.startswith(o, i))
            if op in ("&", "(", ")", "|&", ";;", ";&"):
                raise _Reject("shell construct")
            if op in _REDIRECT_OPS and has and not quoted and "".join(buf).isdigit():
                buf, has, exp, quoted = [], False, False, False  # `2>file`: the fd number
            else:
                flush()
            i += len(op)
            toks.append(O(op))
            if op in ("<<", "<<-"):
                while i < n and cmd[i] in " \t":
                    i += 1
                m = re.compile(r"""(?:'([A-Za-z_]\w*)'|"([A-Za-z_]\w*)"|([A-Za-z_]\w*))(?=[\s;&|<>)]|$)""").match(cmd, i)
                if not m:
                    raise _Reject("heredoc delimiter")
                h = H(m.group(1) or m.group(2) or m.group(3), m.group(3) is None, op == "<<-")
                toks.append(h)
                pend.append(h)
                i = m.end()
        else:
            buf.append(c)
            has = True
            i += 1
    flush()
    if pend:
        raise _Reject("heredoc without body")
    return toks


class _Seg:
    def __init__(self, before: str):
        self.toks: list = []
        self.before = before
        self.after = ""


def _segments(toks: list) -> list[_Seg]:
    segs: list[_Seg] = []
    cur = _Seg("")
    prev_sep = ""
    for t in toks:
        if isinstance(t, O) and str(t) in _SEP_OPS:
            sep = str(t)
            if not cur.toks:
                if not (sep == "\n" and prev_sep in ("", "\n", ";")):  # blank lines / `;` then newline are fine
                    raise _Reject("empty command")
                prev_sep = sep
                continue
            cur.after = sep
            segs.append(cur)
            cur = _Seg(sep)
            prev_sep = sep
        else:
            cur.toks.append(t)
    if cur.toks:
        segs.append(cur)
    elif prev_sep in ("&&", "||", "|"):
        raise _Reject("dangling operator")
    return segs



class _Ctx:
    def __init__(self, root: str):
        self.root = root
        self.cur = root
        self.kinds: set[str] = set()
        self.non_cd = False

    def inside(self, path: str) -> bool:
        return path == self.root or path.startswith(self.root.rstrip("/") + "/")

    def _check(self, p: str) -> str:
        if not self.inside(p):
            raise _Reject("outside project")
        if any(part.casefold() == ".git" for part in p[len(self.root):].split("/")):
            raise _Reject("git metadata")
        return p

    def need_in(self, tok, cur: str | None = None) -> str:
        """The realpath of a literal in-project path word (for cd / -projectPath). No globs."""
        t = str(tok)
        if not t or getattr(tok, "exp", False) or any(c in t for c in "$`~{}\0\n\\" + _GLOB_CH):
            raise _Reject("unresolvable path")
        return self._check(os.path.realpath(os.path.join(cur or self.cur, t)))

    def nosym(self, p: str) -> str:
        """p (normalised, absolute) is inside the project, not in .git, and no existing component is a symlink."""
        self._check(p)
        cur = self.root
        for part in p[len(self.root):].split("/"):
            if not part:
                continue
            cur = os.path.join(cur, part)
            if os.path.islink(cur):
                raise _Reject("symlink in path")
            if not os.path.lexists(cur):
                break
        return p

    def safe_paths(self, tok, *, glob: bool = False) -> list[str]:
        """Absolute in-project paths a word names; none goes through a symlink; no `..`; globs only if asked."""
        t = str(tok)
        if not t or getattr(tok, "exp", False) or any(c in t for c in "$`~{}\0\n\\"):
            raise _Reject("unresolvable path")
        if ".." in t.split("/"):
            raise _Reject("dotdot")
        full = os.path.normpath(os.path.join(self.cur, t))
        if any(c in t for c in _GLOB_CH):
            if not glob:
                raise _Reject("glob")
            cands = sorted(_glob.glob(full))
            if not cands:
                raise _Reject("glob no match")
        else:
            cands = [full]
        return [self.nosym(p) for p in cands]

    def tree_has_symlink(self, p: str) -> bool:
        if os.path.islink(p):
            return True
        n = 0
        for dp, dns, fns in os.walk(p, followlinks=False):
            for x in dns + fns:
                n += 1
                if n > _MAX_TREE or os.path.islink(os.path.join(dp, x)):
                    return True
        return False


def _strip_redirects(toks: list, ctx: _Ctx):
    """-> (words, heredocs, out_files). Only `>`/`>>` to a project file, fd dups (`2>&1`) and /dev/null are
    accepted; every input redirect (`<`, `<<<`, `<&`, `<>`) is rejected. Drops redirect tokens."""
    out: list[W] = []
    hds: list[H] = []
    files: list[str] = []
    i = 0
    while i < len(toks):
        t = toks[i]
        if isinstance(t, H):
            raise _Reject("heredoc placement")
        if not isinstance(t, O):
            out.append(t)
            i += 1
            continue
        op = str(t)
        nxt = toks[i + 1] if i + 1 < len(toks) else None
        if op in (">", ">>", ">|", ">!", ">>!", "&>", "&>>", "&>!", "&>>!"):
            if not isinstance(nxt, W):
                raise _Reject("redirect")
            if str(nxt) != "/dev/null":
                # Only plain `>`/`>>` to a project file is a fast-pathable in-project write. Clobber-override
                # (`>|`, `>!`, `>>!`) and combined stdout+stderr (`&>`) to a real file defer to the classifier.
                if op not in (">", ">>"):
                    raise _Reject("redirect")
                files += ctx.safe_paths(nxt)
        elif op == ">&":
            if not isinstance(nxt, W) or nxt.exp or not re.fullmatch(r"[0-2]|-", str(nxt)):
                raise _Reject("redirect")
        elif op in ("<<", "<<-"):
            if not isinstance(nxt, H):
                raise _Reject("heredoc")
            hds.append(nxt)
        else:
            raise _Reject("input redirect or shell construct")  # <, <<<, <&, <>
        i += 2
    return out, hds, files


def _parse(args, *, short="", short_arg="", long=(), long_arg=(), allow_num=False):
    """Allowlist option parser. -> (positionals, [(flag, value)]). Unknown option -> _Reject."""
    pos: list = []
    opts: list = []
    i = 0
    end = False
    while i < len(args):
        a = args[i]
        i += 1
        if end or a == "-" or not a.startswith("-"):
            pos.append(a)
            continue
        if a == "--":
            end = True
            continue
        if a.startswith("--"):
            name, eq, val = str(a).partition("=")
            if name in long_arg:
                if not eq:
                    if i >= len(args):
                        raise _Reject("option value")
                    val = args[i]
                    i += 1
                opts.append((name, val))
            elif name in long and not eq:
                opts.append((name, None))
            else:
                raise _Reject("unknown option")
            continue
        j = 1
        while j < len(a):
            ch = a[j]
            if ch in short_arg:
                val = a[j + 1:]
                if not val:
                    if i >= len(args):
                        raise _Reject("option value")
                    val = args[i]
                    i += 1
                opts.append(("-" + ch, val))
                break
            if ch in short or (allow_num and ch.isdigit()):
                opts.append(("-" + ch, None))
                j += 1
            else:
                raise _Reject("unknown option")
    return pos, opts


# --- git (read-only, exact flag spellings only) -----------------------------------------------------

_D_LONG = {"--stat", "--name-only", "--name-status", "--numstat", "--shortstat", "--summary", "--patch",
           "--no-patch", "--raw", "--cached", "--staged", "--no-color", "--minimal", "--ignore-all-space",
           "--ignore-space-change", "--ignore-space-at-eol", "--no-renames", "--find-renames", "--check",
           "--exit-code", "--quiet", "--text", "--word-diff", "--full-index", "--binary", "--cc", "--no-ext-diff"}
_D_VAL = {"--unified", "--diff-filter", "--abbrev", "--stat", "--word-diff"}
_L_LONG = _D_LONG | {"--oneline", "--graph", "--decorate", "--no-decorate", "--all", "--no-merges", "--merges",
                     "--first-parent", "--reverse", "--abbrev-commit", "--follow", "--topo-order", "--date-order",
                     "--author-date-order", "--branches", "--tags", "--remotes", "--ancestry-path",
                     "--simplify-by-decoration", "--no-walk", "--source", "--left-right", "--boundary",
                     "--relative-date", "--full-history", "--regexp-ignore-case", "--all-match", "--invert-grep"}
_L_VAL = _D_VAL | {"--pretty", "--format", "--date", "--since", "--until", "--after", "--before", "--author",
                   "--committer", "--grep", "--max-count", "--skip", "--decorate", "--min-parents",
                   "--max-parents"}
_GIT_SPECS = {  # sub: (short flags, short flags taking a value, long flags, long flags with =value, allow -<num>)
    "status": ("sbvz", "", {"--short", "--branch", "--porcelain", "--long", "--ignored", "--no-renames",
                            "--renames", "--show-stash", "--ahead-behind", "--no-ahead-behind"},
               {"--untracked-files", "--ignored", "--porcelain"}, False),
    "diff": ("pubwRMzaqs", "USG", _D_LONG, _D_VAL, False),
    "log": ("pnwbRMzaqsi", "nSGU", _L_LONG, _L_VAL, True),
    "show": ("pwbRMzaqsi", "SGU", _L_LONG, _L_VAL, False),
    "branch": ("arvl", "", {"--all", "--remotes", "--verbose", "--list", "--show-current"}, set(), False),
    "rev-parse": ("q", "", {"--show-toplevel", "--is-inside-work-tree", "--abbrev-ref", "--verify", "--short",
                            "--symbolic-full-name", "--show-prefix", "--show-cdup", "--is-bare-repository",
                            "--quiet", "--symbolic", "--is-inside-git-dir"}, {"--short", "--abbrev-ref"}, False),
    "ls-files": ("cmodsuiktvz", "", {"--cached", "--modified", "--others", "--deleted", "--stage", "--unmerged",
                                     "--ignored", "--exclude-standard", "--full-name", "--error-unmatch",
                                     "--directory", "--no-empty-directory", "--killed", "--eol",
                                     "--deduplicate"}, set(), False),
}
_GIT_EXACT = {"-uno", "-unormal", "-uall", "-vv"}


def _git_parse(args: list, short: str, short_arg: str, long: set, long_val: set, allow_num: bool) -> list:
    """Allowlist parser with exact long-option spellings (no unique-prefix abbreviations). -> positionals."""
    pos: list = []
    i = 0
    end = False
    while i < len(args):
        a = str(args[i])
        i += 1
        if end or a == "-" or not a.startswith("-"):
            pos.append(a)
            continue
        if a == "--":
            end = True
            pos.append("--")
            continue
        if a.startswith("--"):
            name, eq, _val = a.partition("=")
            if (eq and name in long_val) or (not eq and name in long):
                continue
            raise _Reject("git option")
        if a in _GIT_EXACT:
            continue
        j = 1
        while j < len(a):
            ch = a[j]
            if ch in short_arg:
                val = a[j + 1:]
                if not val:
                    if i >= len(args) or str(args[i]).startswith("-"):
                        raise _Reject("git option value")
                    i += 1
                break
            if ch in short or (allow_num and ch.isdigit()):
                j += 1
            else:
                raise _Reject("git option")
    return pos


_SECRET_DIRS = {"secrets", "secret", ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".vault"}


def _secret_pathspec(path: str) -> bool:
    from ..egress import is_secret_file

    t = path.strip()
    if not t or t == "--":
        return False
    parts = [x for x in t.replace("\\", "/").split("/") if x]
    return is_secret_file(t) or any(x.lower() in _SECRET_DIRS for x in parts)


def _check_git(args: list, ctx: _Ctx) -> None:
    rest = list(args)
    while rest and str(rest[0]) in ("--no-pager", "--no-optional-locks"):
        rest = rest[1:]
    if not rest or str(rest[0]) not in _GIT_SPECS:
        raise _Reject("git subcommand")  # add/commit/checkout/... and everything else: classifier
    sub, after = str(rest[0]), rest[1:]
    short, short_arg, long, long_val, num = _GIT_SPECS[sub]
    pos = _git_parse(after, short, short_arg, long, long_val, num)
    if sub == "branch" and pos:
        raise _Reject("git branch args")  # listing only
    if sub in ("status", "log", "diff", "show", "ls-files", "rev-parse"):
        for p in pos:
            if "\n" in p:
                raise _Reject("git arg")
    if sub in ("log", "show", "diff"):
        # committed secrets: `git show HEAD:.env`, `git log -p -- secrets`, `git log -p --all -S API_KEY`
        for a in after:
            sa = str(a)
            if sa.startswith(("-S", "-G", "--pickaxe")):
                raise _Reject("git pickaxe search")
        for p in pos:
            if _secret_pathspec(p.rsplit(":", 1)[-1] if ":" in p else p):
                raise _Reject("git secret path")
    ctx.kinds.add("read")


def _unity_sh_candidates() -> set[str]:
    out: set[str] = set()
    try:
        from ..skills import builtin_skills_dir
    except Exception:  # noqa: BLE001
        return out
    for fn in (builtin_skills_dir,):
        try:
            out.add(os.path.realpath(os.path.join(str(fn()), "headless-ops", "scripts", "unity.sh")))
        except Exception:  # noqa: BLE001
            pass
    return out
def _is_unity_bin(name: str) -> bool:
    if "\\" in name or ".." in name.split("/"):
        return False
    return bool(_UNITY_BIN_RE.fullmatch(os.path.normpath(name) if name.startswith("/") else name))


def _in_logdir(tok, ctx: _Ctx) -> None:
    """A -logFile/--log/-testResults value: a file under <project>/Logs/ or <project>/Temp/ (no symlinks)."""
    p = ctx.safe_paths(tok)[0]
    rel = p[len(ctx.root):].lstrip("/").split("/")
    if len(rel) < 2 or rel[0] not in ("Logs", "Temp"):
        raise _Reject("log path outside Logs/ and Temp/")
    ctx.kinds.add("edit")


def _check_unity_sh(args: list, ctx: _Ctx) -> None:
    saw = False
    pos: list[str] = []
    i = 0
    while i < len(args):
        a = str(args[i])
        val = str(args[i + 1]) if i + 1 < len(args) else None
        if a == "--project":
            if val is None or ctx.need_in(val) != ctx.root:
                raise _Reject("other project")
            saw = True
            i += 2
        elif a == "--timeout":
            if val is None or not val.isdigit():
                raise _Reject("timeout")
            i += 2
        elif a in ("--log", "--results"):
            if val is None:
                raise _Reject("value")
            _in_logdir(args[i + 1], ctx)
            i += 2
        elif a in ("--filter", "--category", "--assembly"):
            if val is None or val.startswith("-") or getattr(args[i + 1], "exp", False):
                raise _Reject("value")
            i += 2
        elif a in ("--accept-apiupdate", "--graphics", "--force", "--allow-empty"):
            i += 1
        elif a.startswith("-"):
            raise _Reject("unity.sh option")  # --unity, exec, menu ... never fast-pathed
        else:
            pos.append(a)
            i += 1
    ok = (pos == ["compile"]) or (len(pos) == 2 and pos[0] == "test" and pos[1].lower() in ("editmode", "edit", "playmode", "play"))
    if not saw or not ok:
        raise _Reject("unity.sh")
    ctx.kinds.add("unity")


def _check_unity(args: list, ctx: _Ctx) -> None:
    saw_project = saw_batch = False
    i = 0
    while i < len(args):
        flag = str(args[i]).lower()
        if flag not in _UNITY_FLAGS:
            raise _Reject("unity flag")  # includes -executeMethod, -buildTarget, -importPackage, -createProject ...
        if flag == "-batchmode":
            saw_batch = True
        if flag in _UNITY_VALUE_FLAGS:
            if i + 1 >= len(args):
                raise _Reject("unity flag value")
            val = args[i + 1]
            if flag == "-projectpath":
                if ctx.need_in(val) != ctx.root:
                    raise _Reject("other project")
                saw_project = True
            elif flag in ("-testresults", "-logfile"):
                if not (flag == "-logfile" and str(val) == "-"):
                    _in_logdir(val, ctx)
            elif getattr(val, "exp", False) or str(val).startswith("-"):
                raise _Reject("unity value")
            i += 1
        i += 1
    if not (saw_project and saw_batch):
        raise _Reject("unity without projectPath/-batchmode")
    ctx.kinds.add("unity")


def _sed_script_ok(s: str) -> None:
    """Accept only scripts built from s, y, d, p, P, q, Q, n, N, g/G/h/H/x, =, {, }, a/i/c with simple
    addresses; s flags only g p i I m M digits. Anything else (w W e r R f l ...) raises."""
    n = len(s)
    if "\n" in s:
        raise _Reject("sed multiline")

    def skip_re(i: int, d: str) -> int:
        while i < n:
            c = s[i]
            if c == "\\":
                i += 2
            elif c == "[":
                j = i + 1
                if j < n and s[j] == "^":
                    j += 1
                if j < n and s[j] == "]":
                    j += 1
                while j < n and s[j] != "]":
                    if s[j] == d:
                        raise _Reject("sed delimiter in bracket")
                    j += 1
                if j >= n:
                    raise _Reject("sed bracket")
                i = j + 1
            elif c == d:
                return i + 1
            else:
                i += 1
        raise _Reject("sed unterminated")

    def skip_repl(i: int, d: str) -> int:
        while i < n:
            if s[i] == "\\":
                i += 2
            elif s[i] == d:
                return i + 1
            else:
                i += 1
        raise _Reject("sed unterminated")

    def end_ok(i: int) -> None:
        if i < n and s[i] not in " ;}":
            raise _Reject("sed trailing")

    i, depth = 0, 0
    while True:
        while i < n and s[i] in " ;":
            i += 1
        if i >= n:
            break
        for _ in range(2):  # up to two addresses
            if i < n and s[i].isdigit():
                while i < n and s[i].isdigit():
                    i += 1
                if i < n and s[i] == "~":
                    i += 1
                    while i < n and s[i].isdigit():
                        i += 1
            elif i < n and s[i] == "$":
                i += 1
            elif i < n and s[i] == "/":
                i = skip_re(i + 1, "/")
                while i < n and s[i] in "IM":
                    i += 1
            elif i < n and s[i] == "\\" and i + 1 < n:
                i = skip_re(i + 2, s[i + 1])
                while i < n and s[i] in "IM":
                    i += 1
            elif i < n and s[i] in "+~" and i > 0 and s[i - 1] == ",":
                i += 1
                while i < n and s[i].isdigit():
                    i += 1
            else:
                break
            if i < n and s[i] == ",":
                i += 1
            else:
                break
        while i < n and s[i] in " !":
            i += 1
        if i >= n:
            raise _Reject("sed address without command")
        c = s[i]
        i += 1
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth < 0:
                raise _Reject("sed brace")
            end_ok(i)
        elif c in "dpPnNgGhHxD=":
            end_ok(i)
        elif c in "qQ":
            while i < n and s[i].isdigit():
                i += 1
            end_ok(i)
        elif c == "s":
            if i >= n or s[i].isalnum() or s[i] in " \\;\n":
                raise _Reject("sed delimiter")
            d = s[i]
            i = skip_repl(skip_re(i + 1, d), d)
            while i < n and s[i] in "gpiImM0123456789":
                i += 1
            end_ok(i)
        elif c == "y":
            if i >= n or s[i].isalnum() or s[i] in " \\;\n":
                raise _Reject("sed delimiter")
            d = s[i]
            i = skip_repl(skip_repl(i + 1, d), d)
            end_ok(i)
        elif c in "aic":
            i = n  # the rest of the script is text
        else:
            raise _Reject("sed command")
    if depth != 0:
        raise _Reject("sed brace")


def _check_sed(args: list, ctx: _Ctx) -> None:
    inplace = False
    scripts: list[str] = []
    rest: list = []
    i = 0
    end = False
    while i < len(args):
        a = args[i]
        i += 1
        if end or a == "-" or not a.startswith("-"):
            rest.append(a)
            continue
        if a == "--":
            end = True
            continue
        if a.startswith("--"):
            name, eq, val = str(a).partition("=")
            if name == "--in-place":
                if eq and not _SUFFIX_RE.fullmatch(val):
                    raise _Reject("sed suffix")
                inplace = True
            elif name in ("--quiet", "--silent", "--regexp-extended", "--separate") and not eq:
                pass
            elif name == "--expression":
                if not eq:
                    if i >= len(args):
                        raise _Reject("sed -e")
                    val = args[i]
                    i += 1
                scripts.append(str(val))
            else:
                raise _Reject("sed flag")
            continue
        j = 1
        while j < len(a):
            ch = a[j]
            if ch in "nErs":
                j += 1
            elif ch == "e":
                val = a[j + 1:]
                if not val:
                    if i >= len(args):
                        raise _Reject("sed -e")
                    val = args[i]
                    i += 1
                scripts.append(str(val))
                break
            elif ch == "i":
                suf = a[j + 1:]
                if not _SUFFIX_RE.fullmatch(suf):
                    raise _Reject("sed suffix")
                if not suf and i < len(args) and args[i] == "":  # BSD `-i ''`
                    i += 1
                inplace = True
                break
            else:
                raise _Reject("sed flag")
    if not scripts:
        if not rest:
            raise _Reject("sed")
        scripts.append(str(rest[0]))
        rest = rest[1:]
    for sc in scripts:
        _sed_script_ok(sc)
    if inplace:
        if not rest:
            raise _Reject("sed")
        for f in rest:
            ctx.safe_paths(f, glob=True)
        ctx.kinds.add("edit")
    else:
        _check_paths(rest, ctx)
        ctx.kinds.add("read")


def _check_paths(files: list, ctx: _Ctx) -> None:
    """Every word is a file operand: inside the project, no symlink, not a secret (sed -n p FILE)."""
    from ..egress import is_secret_file

    for a in files:
        t = str(a)
        if t == "-" or not t:
            continue
        globby = not a.quoted and any(c in t for c in _GLOB_CH)
        for full in ctx.safe_paths(a, glob=globby):
            if is_secret_file(full) or _secret_pathspec(os.path.relpath(full, ctx.root)):
                raise _Reject("secret file")
_FIND_LEAD = {"-H", "-L", "-P", "-E", "-X", "-d", "-s", "-x"}


def _find_split(args: list) -> tuple[list, list]:
    """(start paths, expression words) for find; leading option letters are skipped, -f is refused."""
    i = 0
    while i < len(args) and str(args[i]) in _FIND_LEAD:
        i += 1
    if i < len(args) and str(args[i]) in ("-f", "-D", "-O0", "-O1", "-O2", "-O3"):
        raise _Reject("find option")
    j = i
    while j < len(args) and not str(args[j]).startswith(("-", "(", "!")):
        j += 1
    return list(args[i:j]), list(args[j:])


def _check_find(args: list, ctx: _Ctx) -> None:
    _find_split(args)
    if any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir") or a.startswith("-fprint") or a.startswith("-fls")
           for a in args):
        raise _Reject("find action")
    ctx.kinds.add("read")


_HEXNUM = re.compile(r"[+-]?(0x)?[0-9a-fA-F]+")


def _check_xxd(args: list, ctx: _Ctx) -> None:
    pos: list = []
    i = 0
    while i < len(args):
        a = str(args[i])
        if a in ("-p", "-ps", "-postscript", "-plain", "-u", "-b", "-bits", "-i", "-include", "-e", "-E", "-a",
                 "-autoskip"):
            i += 1
        elif a in ("-c", "-cols", "-g", "-groupsize", "-l", "-len", "-s", "-seek"):
            if i + 1 >= len(args) or not _HEXNUM.fullmatch(str(args[i + 1])):
                raise _Reject("xxd value")
            i += 2
        elif a.startswith("-") and a != "-":
            raise _Reject("xxd flag")  # notably -r (revert: writes a file)
        else:
            pos.append(a)
            i += 1
    if len(pos) > 1:
        raise _Reject("xxd output file")
    ctx.kinds.add("read")


def _check_rg(args: list, ctx: _Ctx) -> None:
    _parse(args, short="niIlcwFSsuHhvqaLUo0", short_arg="eAB" "Cmgtfj",
           long=("--files", "--hidden", "--no-heading", "--heading", "--line-number", "--ignore-case", "--smart-case",
                 "--case-sensitive", "--files-with-matches", "--files-without-match", "--count", "--word-regexp",
                 "--fixed-strings", "--no-ignore", "--follow", "--no-line-number", "--invert-match", "--only-matching",
                 "--quiet", "--text", "--column", "--no-messages", "--with-filename", "--no-filename"),
           long_arg=("--glob", "--iglob", "--type", "--type-not", "--max-count", "--after-context", "--before-context",
                     "--context", "--regexp", "--color", "--max-depth", "--file", "--threads"))
    ctx.kinds.add("read")  # never --pre / --search-zip / -z / --hostname-bin / --generate


def _check_sort(args: list, ctx: _Ctx) -> None:
    _parse(args, short="nrufbdigVMsRzcC", short_arg="ktS",
           long=("--numeric-sort", "--reverse", "--unique", "--ignore-case", "--version-sort", "--stable",
                 "--human-numeric-sort", "--general-numeric-sort", "--month-sort", "--ignore-leading-blanks",
                 "--dictionary-order", "--zero-terminated", "--check"),
           long_arg=("--key", "--field-separator", "--buffer-size"))
    ctx.kinds.add("read")  # never -o/--output, -T, --compress-program, --files0-from


def _check_uniq(args: list, ctx: _Ctx) -> None:
    pos, _ = _parse(args, short="cduizD", short_arg="fsw",
                    long=("--count", "--repeated", "--unique", "--ignore-case", "--zero-terminated"),
                    long_arg=("--skip-fields", "--skip-chars", "--check-chars"))
    if len(pos) > 1:
        raise _Reject("uniq output file")
    ctx.kinds.add("read")


def _check_file(args: list, ctx: _Ctx) -> None:
    _parse(args, short="biILhsk", long=("--brief", "--mime", "--mime-type", "--mime-encoding"))
    ctx.kinds.add("read")


def _check_date(args: list, ctx: _Ctx) -> None:
    for a in args:
        if not re.fullmatch(r"\+.*|-u|-R|--utc|--rfc-2822|-I[a-z]*|--iso-8601(=[a-z]+)?|-v[-+0-9a-zA-Z]+", str(a)):
            raise _Reject("date")  # `date MMDDhhmm` would set the clock
    ctx.kinds.add("read")


def _check_mkdir(args: list, ctx: _Ctx) -> None:
    targets, _ = _parse(args, short="p")
    if not targets:
        raise _Reject("mkdir")
    for p in targets:
        ctx.safe_paths(p)
    ctx.kinds.add("edit")


def _check_touch(args: list, ctx: _Ctx) -> None:
    if not args or any(str(a).startswith("-") for a in args):
        raise _Reject("touch")
    for p in args:
        ctx.safe_paths(p)
    ctx.kinds.add("edit")


def _check_tee(args: list, hds: list, ctx: _Ctx) -> None:
    targets, _ = _parse(args, short="a")
    if not targets or len(hds) != 1:
        raise _Reject("tee")
    for p in targets:
        ctx.safe_paths(p)
    ctx.kinds.add("edit")


def _check_cpmv(base: str, args: list, ctx: _Ctx) -> None:
    """cp/mv: no flags except -n -f -v; sources/dest in the project, none being or containing a symlink."""
    pos, _ = _parse(args, short="nfv")
    if len(pos) < 2:
        raise _Reject(base)
    srcs: list[str] = []
    for s in pos[:-1]:
        for p in ctx.safe_paths(s, glob=True):
            if not os.path.lexists(p) or ctx.tree_has_symlink(p) or p == ctx.root:
                raise _Reject("source")
            if base == "cp" and os.path.isdir(p):
                raise _Reject("cp directory")  # recursive copies are never fast-pathed
            srcs.append(p)
    dest = ctx.safe_paths(pos[-1])[0]
    if dest == ctx.root and not os.path.isdir(dest):
        raise _Reject("dest")
    if os.path.isdir(dest):
        for p in srcs:  # the file actually written: dest/<name>; it must not be a symlink either
            ctx.nosym(os.path.join(dest, os.path.basename(p)))
    elif len(srcs) > 1:
        raise _Reject("many sources, dest not a directory")
    ctx.kinds.add("edit")


def _bare_command(name: str) -> str | None:
    """The command's base name when it is a bare name or lives in a standard system bin dir; else None."""
    if "/" not in name:
        return name
    d, _, b = name.rpartition("/")
    return b if d in _SYS_BIN_DIRS else None


# commands with explicit flag allowlists (anything else in the list is an unknown flag -> None)
_STRICT = {
    "ls": dict(short="1aAbBcCdFgGhHiklLmnopqrRsStuUxX",
               long=("--all", "--almost-all", "--human-readable", "--recursive", "--reverse", "--size",
                     "--classify", "--directory", "--inode", "--dereference")),
    "head": dict(short="qv", short_arg="nc", long=("--quiet", "--silent", "--verbose"), long_arg=("--lines", "--bytes"),
                 allow_num=True),
    "tail": dict(short="qv", short_arg="nc", long=("--quiet", "--silent", "--verbose"), long_arg=("--lines", "--bytes"),
                 allow_num=True),
    "wc": dict(short="clmwL", long=("--lines", "--words", "--bytes", "--chars", "--max-line-length")),
    "stat": dict(short="FLlnqrstxP", short_arg="cf", long=("--dereference", "--terse"), long_arg=("--format",)),
    "du": dict(short="ahskmgcxHLP", short_arg="d", long=("--summarize", "--human-readable", "--total", "--all"),
               long_arg=("--max-depth",)),
    "df": dict(short="hHkmgiPTl", long=("--human-readable", "--local", "--total")),
    "diff": dict(short="uqrNiwbBEcsy", short_arg="UC",
                 long=("--brief", "--recursive", "--ignore-case", "--ignore-all-space", "--new-file", "--unified",
                       "--report-identical-files", "--side-by-side", "--ignore-space-change")),
}
_GREP = dict(short="EFGPHIiLlnoqrRsTUuVvwxzaZhcby", short_arg="ABCmef",
             long=("--ignore-case", "--line-number", "--count", "--files-with-matches", "--files-without-match",
                   "--invert-match", "--word-regexp", "--line-regexp", "--extended-regexp", "--fixed-strings",
                   "--recursive", "--no-messages", "--quiet", "--silent", "--only-matching", "--with-filename",
                   "--no-filename", "--null"),
             long_arg=("--regexp", "--max-count", "--after-context", "--before-context", "--context", "--include",
                       "--exclude", "--exclude-dir"),
             allow_num=True)
_CAT = dict(short="AbeEnstTuv", long=("--number", "--number-nonblank", "--show-all", "--squeeze-blank", "--show-ends",
                                      "--show-tabs", "--show-nonprinting"))


_INERT_READ = {"cut", "nl", "od", "hexdump", "shasum", "md5", "md5sum", "sha256sum", "paste", "column", "fold", "rev",
               "expand", "comm", "cmp", "jq", "realpath", "readlink", "sed"}
_JQ_BAD = re.compile(r"\benv\b|\$ENV|\$__prog|input_filename|\binclude\b|\bimport\b|\binput(?:s)?\b|\$__loc__")
_JQ_BAD_FLAGS = {"--rawfile", "--slurpfile", "--argfile", "-f", "--from-file", "-L", "--seq", "--stream"}


def _check_jq(args: list) -> None:
    for a in args:
        t = str(a)
        if t in _JQ_BAD_FLAGS or t.startswith(("--rawfile", "--slurpfile", "--argfile", "--from-file", "-L")) \
                or _JQ_BAD.search(t):
            raise _Reject("jq file or environment access")


_READERS = {"cat", "grep", "egrep", "fgrep", "xxd", "rg", "sort", "uniq", "file", "find"}
_RECURSIVE = {"rg", "find"}


def _tree_has_secret(p: str) -> bool:
    from ..egress import is_secret_file

    if not os.path.isdir(p):
        return is_secret_file(p)
    n = 0
    for dp, dns, fns in os.walk(p, followlinks=False):
        dns[:] = [d for d in dns if d not in (".git", "node_modules", "Library", "Temp")]
        for f in fns:
            n += 1
            if n > _MAX_TREE or is_secret_file(f):
                return True
    return False


def _check_read_operands(base: str, args: list, ctx: _Ctx) -> None:
    """Every path a read-only command names stays in the project and isn't a secret (red team rt07 F1/F2):
    `cat ../other/x`, `cat .en?`, `rg AKIA ~`, `grep -r KEY .` over a .env, `find / -name '*.pem'`."""
    from ..egress import is_secret_file

    recursive = base in _RECURSIVE or any(str(a).startswith("-") and not str(a).startswith("--") and
                                          ("r" in str(a)[1:] or "R" in str(a)[1:]) or str(a) in ("--recursive",
                                          "--dereference-recursive") for a in args) and base in ("grep", "egrep", "fgrep")
    stop = False
    if base == "find":
        starts, expr = _find_split(args)
        _check_paths(starts, ctx)
        for k, e in enumerate(expr):
            if str(e).startswith(("-newer", "-anewer", "-cnewer", "-samefile")) and k + 1 < len(expr):
                _check_paths([expr[k + 1]], ctx)
        if not starts:
            if _tree_has_secret(ctx.cur):
                raise _Reject("recursive read over a secret file")
        for st in starts:
            for full in ctx.safe_paths(st, glob=not st.quoted and any(c in str(st) for c in _GLOB_CH)):
                if os.path.isdir(full) and _tree_has_secret(full):
                    raise _Reject("recursive read over a secret file")
        return
    for a in args:
        t = str(a)
        if t.startswith("-") or not t:
            continue
        globby = not a.quoted and any(c in t for c in _GLOB_CH)
        if not ("/" in t or t.startswith((".", "~")) or globby or os.path.lexists(os.path.join(ctx.cur, t))):
            continue  # a grep / rg pattern word
        for full in ctx.safe_paths(a, glob=globby):
            if is_secret_file(full) or (base in _INERT_READ and _secret_pathspec(os.path.relpath(full, ctx.root))):
                raise _Reject("secret file")
            if recursive and os.path.isdir(full) and _tree_has_secret(full):
                raise _Reject("recursive read over a secret file")
    if recursive and not any(not str(a).startswith("-") and (os.path.lexists(os.path.join(ctx.cur, str(a)))) for a in args):
        if _tree_has_secret(ctx.cur):  # rg PATTERN / grep -r PATTERN with no path: the current folder
            raise _Reject("recursive read over a secret file")


def _check_segment(seg: _Seg, ctx: _Ctx, sole: bool) -> None:
    toks, hds, out_files = _strip_redirects(seg.toks, ctx)
    if not toks:
        raise _Reject("bare redirection")  # `> f`, `< f`
    name, args = toks[0], toks[1:]
    if _ASSIGN_RE.match(str(name)):
        raise _Reject("assignment")
    if name.exp:
        raise _Reject("expanded command name")
    if any(a.exp for a in args):
        raise _Reject("expansion in args")
    if name == "cd":
        if (ctx.non_cd or len(args) != 1 or seg.before == "|" or seg.after == "|" or hds or out_files
                or str(args[0]).startswith("-")):
            raise _Reject("cd")
        tgt = str(args[0])
        if os.environ.get("CDPATH") and not tgt.startswith(("/", "./", "../")):
            raise _Reject("cd CDPATH")
        p = ctx.need_in(args[0])
        if not os.path.isdir(p) or not os.access(p, os.X_OK):
            raise _Reject("cd target")
        ctx.cur = p
        return
    ctx.non_cd = True
    if hds and (not all(h.quoted for h in hds)):
        raise _Reject("expanding heredoc")
    unity_sh = _unity_sh_candidates() if "/" in name else set()
    if name.startswith("/") and os.path.realpath(name) in unity_sh:
        if hds or out_files:
            raise _Reject("unity.sh redirect")
        _check_unity_sh(args, ctx)
        return
    if "/" in name and _is_unity_bin(str(name)):
        if hds or out_files:
            raise _Reject("unity redirect")
        _check_unity(args, ctx)
        return
    base = _bare_command(str(name))
    if base is None:
        raise _Reject("command path")
    if hds and base not in ("cat", "tee"):
        raise _Reject("heredoc")
    if out_files and base not in ("cat", "echo", "printf"):
        raise _Reject("redirect target on this command")
    if base in _READERS or base in _STRICT or (base in _INERT_READ and base != "sed"):
        if base == "jq":
            _check_jq(args)
        _check_read_operands(base, args, ctx)
    if base in ("cp", "mv"):
        if not sole or hds:
            raise _Reject("cp/mv must be the only command")
        _check_cpmv(base, args, ctx)
    elif base == "git":
        if hds:
            raise _Reject("git heredoc")
        _check_git(args, ctx)
    elif base == "sed":
        _check_sed(args, ctx)
    elif base == "mkdir":
        _check_mkdir(args, ctx)
    elif base == "touch":
        _check_touch(args, ctx)
    elif base == "tee":
        _check_tee(args, hds, ctx)
    elif base == "cat":
        if out_files:
            if args:
                raise _Reject("cat > file with operands")
            ctx.kinds.add("edit")
        else:
            _parse(args, **_CAT)
            ctx.kinds.add("read")
    elif base == "echo":
        ctx.kinds.add("edit" if out_files else "read")
    elif base == "printf":
        if not args or str(args[0]).startswith("-"):
            raise _Reject("printf option")  # notably -v
        ctx.kinds.add("edit" if out_files else "read")
    elif base in ("grep", "egrep", "fgrep"):
        _parse(args, **_GREP)
        ctx.kinds.add("read")
    elif base in _STRICT:
        _parse(args, **_STRICT[base])
        ctx.kinds.add("read")
    elif base in ("find", "xxd", "rg", "sort", "uniq", "file", "date"):
        {"find": _check_find, "xxd": _check_xxd, "rg": _check_rg, "sort": _check_sort, "uniq": _check_uniq,
         "file": _check_file, "date": _check_date}[base](args, ctx)
    elif base in _INERT:
        ctx.kinds.add("read")
    else:
        raise _Reject(f"command not fast-pathed: {base}")  # python, bash, rm, chmod, make, npm, eval, ...


_LABELS = (("unity", "Unity batchmode on this project"), ("edit", "in-project edit"),
           ("read", "read-only command"))


def fast_path_reason(command: str, cwd: str | None) -> str | None:
    """A short reason when the command is provably safe (see module doc), else None."""
    try:
        if not isinstance(command, str) or not command.strip() or not cwd or "\0" in command:
            return None
        from .auto_mode import always_ask_reason

        if always_ask_reason(command, cwd):
            return None
        root = os.path.realpath(cwd)
        if not os.path.isdir(root):
            return None
        toks = _lex(command)
        segs = _segments(toks)
        if not segs:
            return None
        if any(str(s.after) not in ("", *_OK_SEPS) or str(s.before) not in ("", *_OK_SEPS) for s in segs):
            return None
        n_real = sum(1 for s in segs if not (len(s.toks) == 2 and str(s.toks[0]) == "cd"))
        ctx = _Ctx(root)
        piped = any(s.after == "|" for s in segs)
        total: set[str] = set()
        for k, seg in enumerate(segs):
            if str(seg.toks[0]) == "cd" and k != 0:
                return None  # only a leading cd
            ctx.kinds = set()
            _check_segment(seg, ctx, sole=(n_real == 1))
            if piped and not ctx.kinds <= {"read"}:
                return None  # pipelines only between read-only commands
            total |= ctx.kinds
        for kind, label in _LABELS:
            if kind in total:
                return label
        return "read-only command"
    except _Reject:
        return None
    except Exception:  # noqa: BLE001 never let a parsing surprise allow anything
        return None
