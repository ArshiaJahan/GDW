"""One OS sandbox for every agent process GDW launches.

macOS: Seatbelt (``sandbox-exec``) with a generated SBPL profile. Default allow,
then writes are denied outside the project/worktrees/scratch/temp/tool dirs,
credential stores are unreadable, and (optionally) network is loopback-only so
traffic must go through GDW's proxy. Windows: not supported yet (argv unchanged).

Fail closed: bad paths raise ``SandboxError``; callers must not fall back to an
unsandboxed launch when sandboxing was requested and ``available()`` is False.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable

SANDBOX_EXEC = "/usr/bin/sandbox-exec"

# Relative to HOME.
_TOOL_WRITE_DIRS = (
    ".claude", ".codex",
    "Library/Caches", "Library/Unity", "Library/Logs/Unity",
)
# Inside ~/.claude and ~/.codex only these children are writable (the CLIs' sessions, logs, caches and state);
# anything else there, existing or new, is read-only, so nothing can be planted that the CLI loads later.
# A name also covers "<name>.<suffix>" (temp, lock, -wal/-shm files are matched by the regexes).
_TOOL_DIR_ALLOW = {
    ".claude": ("projects", "todos", "shell-snapshots", "session-env", "file-history", "plans", "statsig",
                "telemetry", "cache", "debug", "ide", "history.jsonl", "sessions", "backups", ".last-cleanup",
                "mcp-needs-auth-cache.json", "stats-cache.json", "logs", "paste-cache", "image-cache", "tasks",
                "usage-data", ".claude.json"),
    ".codex": ("sessions", "archived_sessions", "log", "logs", "history.jsonl", "models_cache.json", "auth.json",
               "auth.lock", "version.json", "installation_id", "internal_storage.json", ".codex-global-state.json",
               ".tmp", "tmp", "cache", "shell_snapshots", "thread-writer-locks", "sqlite", ".sqlite-maintenance.lock",
               "generated_images", "ipc"),
}
_TOOL_DIR_ALLOW["Library/Caches"] = (
    # ~/Library/Caches: only the agent CLIs' own caches, Unity's and Python's. Everything else there (other apps'
    # update staging *.ShipIt, plugin caches, package-manager caches) is read-only (red team round 2).
    "claude-cli-nodejs", "Codex", "com.openai.codex", "Unity", "com.unity3d.UnityEditor", "com.apple.python")
_TOOL_DIR_ALLOW_REGEX = {".codex": (r"[a-z_]+_[0-9]+\.sqlite(-wal|-shm|-journal)?",)}
# Package-manager caches under ~/Library/Caches that the user's own tools later run code from: read-only. The
# agent's package managers use GDW's per-project agent cache instead (agent_launch sets their cache variables).
_DENY_WRITE_CACHES = ("Homebrew", "pip", "pypoetry", "pnpm", "Yarn", "node-gyp", "go-build", "deno", "ms-playwright",
                      "typescript", "CocoaPods", "org.swift.swiftpm", "uv", "bun", "pre-commit")
_TOOL_WRITE_FILES = (".claude.json",)  # also matches .claude.json.* temp/lock files
_ABS_WRITE_DIRS = ("/private/tmp", "/private/var/folders", "/dev", "/Library/Application Support/Unity")
_DENY_READ_HOME = (
    ".ssh", ".aws", ".gnupg", ".config/gh", ".netrc", ".docker/config.json",
    ".git-credentials", ".config/git/credentials", ".config/gcloud", ".azure", ".kube", ".pypirc",
    ".cargo/credentials.toml", ".config/op", ".terraform.d/credentials.tfrc.json",
    # shell and REPL history: pasted tokens and passwords end up here
    ".zsh_history", ".bash_history", ".zsh_sessions", ".bash_sessions", ".python_history", ".node_repl_history",
    ".psql_history", ".mysql_history", ".sqlite_history", ".lesshst",
    "Library/Keychains", "Library/Messages", "Library/Mail",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Firefox",
    "Library/Application Support/Arc",
    "Library/Application Support/Microsoft Edge",
    "Library/Safari", "Library/Containers/com.apple.Safari",
    "Library/Cookies",
)
_MDNS_SOCKET = "/private/var/run/mDNSResponder"
# [sandbox] hide_home: what stays readable in the home folder (shell startup files, git settings, toolchains).
HOME_KEEP = (
    ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout", ".bashrc", ".bash_profile", ".profile", ".inputrc",
    ".gitconfig", ".gitignore_global", ".gitattributes", ".config/git", ".config/uv", ".config/pip",
    ".config/starship.toml", ".npmrc", ".yarnrc", ".yarnrc.yml", ".editorconfig", ".local", ".cargo", ".rustup",
    ".nvm", ".pyenv", ".rbenv", ".volta", ".bun", ".deno", ".fnm", ".asdf", ".sdkman", ".dotnet", ".nuget",
    ".gradle", ".m2", "go", ".swiftpm", ".oh-my-zsh", ".p10k.zsh", ".claude.json", "Applications",
    "Library/Preferences", "Library/Python", "Library/pnpm", "Library/Application Support/Unity",
    "Library/Application Support/UnityHub", "Library/Developer", "Library/Fonts",
)
# Inside the writable tool folders, files that make a LATER process (outside this sandbox) run something:
# Claude Code / Codex settings with hooks, MCP servers, plugins, agents, commands and global instructions.
_DENY_WRITE_HOME = (
    ".claude/settings.json", ".claude/settings.local.json", ".claude/CLAUDE.md", ".claude/hooks",
    ".claude/agents", ".claude/commands", ".claude/skills", ".claude/plugins", ".claude/output-styles",
    ".claude/statusline.sh", ".claude/keybindings.json", ".codex/config.toml", ".codex/AGENTS.md",
    ".codex/prompts", ".codex/rules", ".codex/AGENTS.override.md", ".claude/rules", ".claude/local",
    # caches a login shell or git sources later
    ".cache/p10k-instant-prompt", ".cache/gitstatus", ".cache/zsh", ".cache/pre-commit", ".cache/prezto",
    ".cache/oh-my-zsh",
)
_DENY_WRITE_HOME_REGEX = (r"\.cache/p10k-[^/]*", r"\.cache/zcompdump[^/]*", r"\.zcompdump[^/]*",
                          # Claude Code's per-project memory: loaded into later sessions' prompts, outside GDW too
                          r"\.claude/projects/[^/]+/memory", r"\.claude/projects/[^/]+/CLAUDE\.md")
# Programs that hand work to launchd / LaunchServices / other apps, which run it OUTSIDE the sandbox.
_DENY_EXEC = ("/bin/launchctl", "/usr/bin/osascript", "/usr/bin/open", "/usr/bin/automator",
              "/usr/bin/shortcuts", "/usr/sbin/cron", "/usr/bin/crontab", "/usr/bin/at", "/usr/bin/batch",
              "/usr/bin/ssh", "/usr/bin/scp", "/usr/bin/sftp", "/usr/sbin/lsof")
# sysctl tables that list every socket on the Mac (netstat): other apps' local ports, GDW's included.
_DENY_SYSCTL_PREFIX = ("net.inet.tcp.pcblist", "net.inet.udp.pcblist", "net.inet.raw.pcblist", "net.local.")
# Local sockets that can open network connections or run containers on the agent's behalf.
_DENY_SOCKETS_HOME = (".docker/run/docker.sock", ".colima", ".orbstack/run/docker.sock",
                      ".lima", ".rd/docker.sock")
_DENY_SOCKETS_ABS = ("/private/var/run/docker.sock", "/var/run/docker.sock")


class SandboxError(ValueError):
    pass


def available() -> tuple[bool, str]:
    """(usable, reason). Probes sandbox-exec once (it fails when already nested)."""
    if sys.platform == "win32":
        return False, "not supported yet"
    if sys.platform != "darwin":
        return False, f"no sandbox backend for {sys.platform}"
    if not os.access(SANDBOX_EXEC, os.X_OK):
        return False, "sandbox-exec not found"
    try:
        r = subprocess.run(
            [SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
            capture_output=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"sandbox-exec probe failed: {e}"
    if r.returncode != 0:
        return False, "sandbox-exec cannot apply a profile here: " + r.stderr.decode(errors="replace").strip()[:200]
    return True, "ok"


def _canon(p: str | os.PathLike) -> str:
    s = os.fspath(p)
    if not s or "\x00" in s or "\n" in s or "\r" in s:
        raise SandboxError(f"unsafe path for sandbox profile: {s!r}")
    path = Path(s).expanduser()
    if not path.is_absolute():
        raise SandboxError(f"sandbox paths must be absolute: {s!r}")
    out = os.fspath(path.resolve())  # non-strict: resolves symlinks of the existing prefix
    if "\x00" in out or "\n" in out or "\r" in out:
        raise SandboxError(f"unsafe resolved path for sandbox profile: {out!r}")
    return out


def _q(s: str) -> str:
    """SBPL string literal."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _subpath(p: str) -> str:
    return f"(subpath {_q(p)})"


def _literal(p: str) -> str:
    return f"(literal {_q(p)})"


def _prefix_regex(p: str) -> str:
    rx = "^" + re.escape(p) + r"(\..*)?$"  # p itself or p.<anything> (temp, lock, backup files)
    return f"(regex {_q(rx)})"


def _dedupe(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def build_profile(
    project: str | os.PathLike,
    writable: Iterable[str | os.PathLike] = (),
    deny_read: Iterable[str | os.PathLike] = (),
    proxy_port: int | None = None,
    *,
    home: str | os.PathLike | None = None,
    tmpdir: str | os.PathLike | None = None,
    extra_deny_read_home: Iterable[str] | None = None,
    abs_write_dirs: Iterable[str] | None = None,
    deny_read_except: Iterable[tuple[str | os.PathLike, Iterable[str | os.PathLike]]] = (),
    project_writable: bool = True,
    deny_write: Iterable[str | os.PathLike] = (),
    deny_write_literal: Iterable[str | os.PathLike] = (),
    trash_root: str | os.PathLike | None = None,
    loopback_ports: Iterable[int] = (),
    hide_home: bool = False,
    home_keep: Iterable[str | os.PathLike] = (),
    git_roots: Iterable[str | os.PathLike] = (),
) -> str:
    """Return SBPL text. ``home`` / ``tmpdir`` are overridable for tests. project_writable=False: the project
    stays readable but not writable (Plan mode). hide_home: nothing under the home folder is readable except the
    project, the writable folders, HOME_KEEP (shell and tool setup) and ``home_keep``."""
    home_c = _canon(home if home is not None else Path.home())
    proj = _canon(project)
    if proj == "/" or home_c == proj:
        raise SandboxError("refusing a sandbox whose writable root is / or the whole home folder")
    tmp = tmpdir if tmpdir is not None else os.environ.get("TMPDIR")

    w_dirs = ([proj] if project_writable else []) + [_canon(x) for x in writable]
    for x in w_dirs:
        if x == "/" or x == home_c:
            raise SandboxError("refusing writable root '/' or the whole home folder")
    shared_tmp = {_canon(a) for a in (_ABS_WRITE_DIRS if abs_write_dirs is None else abs_write_dirs)}
    w_dirs += sorted(shared_tmp)
    w_dirs += [_canon(Path(home_c) / d) for d in _TOOL_WRITE_DIRS]
    if tmp:
        w_dirs.append(_canon(tmp))
    w_files = [_canon(Path(home_c) / f) for f in _TOOL_WRITE_FILES]

    r_deny = [_canon(Path(home_c) / d) for d in (_DENY_READ_HOME if extra_deny_read_home is None
                                                  else (*_DENY_READ_HOME, *extra_deny_read_home))]
    r_deny += [_canon(x) for x in deny_read]
    # A project the caller explicitly made readable must not be shadowed by a deny.
    r_deny = [d for d in _dedupe(r_deny) if d != proj]

    L = ["(version 1)", "(allow default)", ";; writes: only listed roots"]
    L.append("(deny file-write*)")
    L.append("(allow file-write*")
    for d in _dedupe(w_dirs):
        L.append("  " + _subpath(d))
    for f in w_files:
        L.append("  " + _literal(f))
        L.append("  " + _prefix_regex(f))
    L.append(")")
    L.append(";; credential stores and other projects: unreadable (and unwritable)")
    L.append("(deny file-read* file-write*")
    for d in r_deny:
        L.append("  " + _subpath(d))
    L.append(")")
    L.append(";; tool config that would run something later, outside the sandbox: read-only")
    L.append("(deny file-write*")
    for f in _DENY_WRITE_HOME:
        L.append("  " + _subpath(_canon(Path(home_c) / f)))
    L.append(")")
    L.append(";; no handing work to launchd, LaunchServices, other apps, cron or remote shells")
    L.append("(deny process-exec")
    for f in _DENY_EXEC:
        L.append("  " + _literal(f))
    L.append(")")
    for rx in _DENY_WRITE_HOME_REGEX:
        L.append(f"(deny file-write* (regex {_q('^' + re.escape(home_c) + '/' + rx + '(/.*)?$')}))")
    # The tool folders themselves can't be moved away or replaced (their protected children would go with them).
    L.append("(deny file-write-unlink file-write-create")
    for d in _TOOL_WRITE_DIRS:
        L.append("  " + _literal(_canon(Path(home_c) / d)))
    L.append(")")
    extra_w = [_canon(x) for x in writable]
    for d, names in _TOOL_DIR_ALLOW.items():
        base = _canon(Path(home_c) / d)
        terms = [_subpath(base), f"(require-not {_literal(base)})"]
        for n in names:
            terms.append(f"(require-not {_subpath(_canon(Path(base) / n))})")
            terms.append(f"(require-not {_prefix_regex(_canon(Path(base) / n))})")
        for rx in _TOOL_DIR_ALLOW_REGEX.get(d, ()):
            terms.append(f"(require-not (regex {_q('^' + re.escape(base) + '/' + rx + '$')}))")
        terms += [f"(require-not {_subpath(x)})" for x in extra_w if x == base or x.startswith(base + "/")]
        L.append(f";; {d}: only the CLI's own state is writable")
        L.append(f"(deny file-write* (require-all {' '.join(terms)}))")
    L.append("(deny file-write*")
    for c in _DENY_WRITE_CACHES:
        L.append("  " + _subpath(_canon(Path(home_c) / "Library/Caches" / c)))
    L.append(")")
    L.append(";; no looking into other processes (open files, ports: lsof) or the Mac's socket tables (netstat)")
    L.append("(deny process-info* (target others))")
    L.append("(deny sysctl-read " + " ".join(f"(sysctl-name-prefix {_q(x)})" for x in _DENY_SYSCTL_PREFIX) + ")")
    L.append(";; no attaching a debugger to (or getting the task port of) any other process: code there runs unsandboxed")
    L.append("(deny mach-priv-task-port)")
    L.append("(deny signal (target others))")
    L.append(";; preferences go through cfprefsd, which writes them outside the sandbox (Terminal startup commands ...)")
    L.append('(deny mach-lookup (global-name "com.apple.cfprefsd.agent") (global-name "com.apple.cfprefsd.daemon"))')
    L.append("(deny user-preference-write)")
    L.append("(deny appleevent-send)")  # no scripting other apps (a copied osascript binary included)
    L.append("(deny lsopen)")  # no LaunchServices opens (a copied `open` binary included)
    socks = [_canon(Path(home_c) / f) for f in _DENY_SOCKETS_HOME] + [os.path.realpath(x) for x in _DENY_SOCKETS_ABS]
    L.append("(deny network-outbound file-read* file-write*")
    for x in _dedupe(socks):
        L.append("  " + _subpath(x))
    L.append(")")
    for parent, keep in deny_read_except:  # a folder unreadable except some of its children (and itself)
        par = _canon(parent)
        if par in ("/", home_c, proj):
            raise SandboxError(f"refusing to hide {par!r}")
        terms = [_subpath(par), f"(require-not {_literal(par)})"]
        terms += [f"(require-not {_subpath(_canon(k))})" for k in keep]
        L.append(f"(deny file-read* file-write* (require-all {' '.join(terms)}))")
    dw = [_canon(x) for x in deny_write]
    dwl = [_canon(x) for x in deny_write_literal]
    if dw or dwl:
        # GDW's own files the agent must not change: trash shims and zsh wrappers (they run in later sessions),
        # the trash settings, and git hooks/config (the user's own git runs them later, outside the sandbox).
        L.append("(deny file-write*")
        L += ["  " + _subpath(x) for x in _dedupe(dw)] + ["  " + _literal(x) for x in _dedupe(dwl)]
        L.append(")")
    if trash_root is not None:
        # Deleted files in the trash can be added to (that's how rm works here) but not changed, emptied or
        # removed from inside: <trash>/<project>/<item>/files/... and each item's manifest.
        tr = re.escape(_canon(trash_root))
        L.append("(deny file-write-data file-write-unlink file-write-mode file-write-flags file-write-xattr "
                 "file-write-setugid file-write-times")
        L.append(f"  (regex {_q('^' + tr + '/[^/]+/[^/]+/files/.+$')})")
        L.append(f"  (regex {_q('^' + tr + '/[^/]+/[^/]+/manifest\\.json$')})")
        L.append(")")
        L.append(f"(deny file-write-unlink (regex {_q('^' + tr + '/[^/]+/[^/]+(/files)?$')}))")
    for root in git_roots:
        # .git hooks, config and info of the repo, its submodules and its worktrees: your own git runs them later,
        # outside the sandbox. Patterns, so submodules and worktrees added from inside are covered too; the letter
        # classes match .GIT and other spellings on a case-insensitive disk.
        g = re.escape(_canon(root)) + "/+" + "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else re.escape(c)
                                                    for c in ".git")
        sub = r"(/+(\./+)*(modules/+.+|worktrees/+[^/]+))?(/+\.)*/+"
        L.append(f"(deny file-write* (regex {_q('^' + g + sub + '(hooks|info)(/.*)?$')}) "
                 f"(regex {_q('^' + g + sub + 'config(\\.worktree)?$')}))")
        # The `.git` entry itself can't be renamed, removed or rewritten: `mv .git x` then a fresh `.git` gitfile
        # (or rewriting a linked worktree's `.git` file in place) would point git at a dir whose config/hooks the
        # agent controls, and the backend's own git would run them. Only the top-level .git of each root is pinned;
        # a nested `git init`/`worktree add` elsewhere is unaffected.
        L.append(f"(deny file-write-unlink file-write-create file-write-data (regex {_q('^' + g + '/*$')}))")
    if hide_home:
        keep = [proj, *_dedupe(w_dirs), *w_files, *[_canon(Path(home_c) / k) for k in HOME_KEEP],
                *[_canon(k) for k in home_keep]]
        terms = [_subpath(home_c), f"(require-not {_literal(home_c)})"]
        terms += [f"(require-not {_subpath(k)})" for k in _dedupe(keep) if k == home_c or k.startswith(home_c + "/")]
        # file-read-data only: stat (realpath, path lookups) keeps working, but no file or folder is opened or listed.
        L.append(";; the rest of the home folder: unreadable")
        L.append(f"(deny file-read-data (require-all {' '.join(terms)}))")
    if proxy_port is not None:
        ports = [proxy_port, *loopback_ports]
        for port in ports:
            if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
                raise SandboxError(f"bad port: {port!r}")
        L += [
            ";; network: only the egress proxy and the listed local ports; no direct DNS",
            "(deny network-outbound)",
            *[f'(allow network-outbound (remote ip "localhost:{port}"))' for port in _dedupe([str(x) for x in ports])],
            ";; local sockets: only ones in the project, the session's own temp and tool folders (no ssh-agent, gpg-agent,",
            ";; daemons, and not the Mac-wide /tmp and /var/folders where other apps keep theirs)",
            "(allow network-outbound",
            *["  " + _subpath(d) for d in _dedupe(w_dirs) if d not in shared_tmp],
            ")",
            f"(deny network-outbound {_literal(_MDNS_SOCKET)})",
        ]
    return "\n".join(L) + "\n"


DEFAULT_LIMITS = {"max_open_files": 10240, "max_file_mb": 8192, "max_new_processes": 2048}
_LIMIT_SH = 'ulimit -n "$1" && ulimit -u "$2" && ulimit -f "$3" && shift 3 && exec "$@"'


def limits(cfg: dict | None = None) -> tuple[int, int, int] | None:
    """(open files, processes, max file size in KiB) for an agent process, from [sandbox] max_open_files,
    max_new_processes (on top of the processes you already run: macOS counts them per user) and max_file_mb.
    Never above the current limits. None off macOS or when [sandbox] limits = false."""
    cfg = cfg or {}
    if sys.platform != "darwin" or cfg.get("limits", True) is False:
        return None
    import resource

    def num(k: str) -> int:
        try:
            return max(1, int(cfg.get(k) or DEFAULT_LIMITS[k]))
        except (TypeError, ValueError):
            return DEFAULT_LIMITS[k]

    def cap(which: int, want: int) -> int:
        soft = resource.getrlimit(which)[0]
        return want if soft == resource.RLIM_INFINITY else min(soft, want)

    try:
        out = subprocess.run(["/bin/ps", "-axo", "uid="], capture_output=True, text=True, encoding="utf-8",
                             timeout=5).stdout
        mine = sum(1 for x in out.split() if x == str(os.getuid()))
    except (OSError, subprocess.SubprocessError):
        mine = 1000
    nofile = cap(resource.RLIMIT_NOFILE, num("max_open_files"))
    nproc = cap(resource.RLIMIT_NPROC, mine + num("max_new_processes"))
    fsize = cap(resource.RLIMIT_FSIZE, num("max_file_mb") * 1024 * 1024) // 1024
    return nofile, nproc, max(1, fsize)


def wrap_argv(argv: list[str], profile_path: str | os.PathLike, lim: tuple[int, int, int] | None = None) -> list[str]:
    """sandbox-exec argv; with ``lim``, first lowers the open-file, process and file-size limits (bash's ulimit,
    sizes in KiB). Lowered hard limits can't be raised again from inside."""
    if sys.platform != "darwin":
        return list(argv)
    inner = [SANDBOX_EXEC, "-f", os.fspath(profile_path), *argv]
    if not lim:
        return inner
    return ["/bin/bash", "-c", _LIMIT_SH, "gdw-limits", *[str(int(x)) for x in lim], *inner]


def write_profile(directory: str | os.PathLike, text: str) -> Path:
    """Atomically write the profile (0600) into ``directory``; name is content-addressed."""
    import hashlib

    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    dest = d / f"sandbox-{hashlib.sha256(text.encode()).hexdigest()[:16]}.sb"
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".sb-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return dest


def wrapper_script(directory: str | os.PathLike, real_cli: str | os.PathLike, profile_path: str | os.PathLike,
                   lim: tuple[int, int, int] | None = None) -> Path:
    """Executable sh script that execs the CLI under sandbox-exec (for SDK ``cli_path``)."""
    cli = os.fspath(real_cli)
    prof = os.fspath(profile_path)
    for s in (cli, prof):
        if not s or "\x00" in s or "\n" in s or "\r" in s:
            raise SandboxError(f"unsafe path for wrapper script: {s!r}")
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    pre = "".join(f"ulimit {o} {int(v)} || exit 1\n" for o, v in zip(("-n", "-u", "-f"), lim)) if lim else ""
    body = (f"#!/bin/bash\n{pre}exec {shlex.quote(SANDBOX_EXEC)} -f {shlex.quote(prof)} {shlex.quote(cli)} \"$@\"\n"
            if lim else f"#!/bin/sh\nexec {shlex.quote(SANDBOX_EXEC)} -f {shlex.quote(prof)} {shlex.quote(cli)} \"$@\"\n")
    import hashlib

    dest = d / f"sandboxed-cli-{hashlib.sha256(body.encode()).hexdigest()[:16]}.sh"
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".sh-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o700)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return dest
