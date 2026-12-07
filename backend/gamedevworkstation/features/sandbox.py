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
    ".claude", ".codex", ".cache", ".npm",
    "Library/Caches", "Library/Unity", "Library/Logs/Unity",
)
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
_DENY_WRITE_HOME_REGEX = (r"\.cache/p10k-[^/]*", r"\.cache/zcompdump[^/]*", r"\.zcompdump[^/]*")
# Programs that hand work to launchd / LaunchServices / other apps, which run it OUTSIDE the sandbox.
_DENY_EXEC = ("/bin/launchctl", "/usr/bin/osascript", "/usr/bin/open", "/usr/bin/automator",
              "/usr/bin/shortcuts", "/usr/sbin/cron", "/usr/bin/crontab", "/usr/bin/at", "/usr/bin/batch",
              "/usr/bin/ssh", "/usr/bin/scp", "/usr/bin/sftp")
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
    return f"(regex {_q('^' + re.escape(p) + '(\\\\..*)?$')})"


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
) -> str:
    """Return SBPL text. ``home`` / ``tmpdir`` are overridable for tests. project_writable=False: the project
    stays readable but not writable (Plan mode)."""
    home_c = _canon(home if home is not None else Path.home())
    proj = _canon(project)
    if proj == "/" or home_c == proj:
        raise SandboxError("refusing a sandbox whose writable root is / or the whole home folder")
    tmp = tmpdir if tmpdir is not None else os.environ.get("TMPDIR")

    w_dirs = ([proj] if project_writable else []) + [_canon(x) for x in writable]
    for x in w_dirs:
        if x == "/" or x == home_c:
            raise SandboxError("refusing writable root '/' or the whole home folder")
    w_dirs += [_canon(a) for a in (_ABS_WRITE_DIRS if abs_write_dirs is None else abs_write_dirs)]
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
    if proxy_port is not None:
        ports = [proxy_port, *loopback_ports]
        for port in ports:
            if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
                raise SandboxError(f"bad port: {port!r}")
        L += [
            ";; network: only the egress proxy and the listed local ports; no direct DNS",
            "(deny network-outbound)",
            *[f'(allow network-outbound (remote ip "localhost:{port}"))' for port in _dedupe([str(x) for x in ports])],
            ";; local sockets: only ones in the project, temp and tool folders (no ssh-agent, gpg-agent, daemons)",
            "(allow network-outbound",
            *["  " + _subpath(d) for d in _dedupe(w_dirs)],
            ")",
            f"(deny network-outbound {_literal(_MDNS_SOCKET)})",
        ]
    return "\n".join(L) + "\n"


def wrap_argv(argv: list[str], profile_path: str | os.PathLike) -> list[str]:
    if sys.platform != "darwin":
        return list(argv)
    return [SANDBOX_EXEC, "-f", os.fspath(profile_path), *argv]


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


def wrapper_script(directory: str | os.PathLike, real_cli: str | os.PathLike, profile_path: str | os.PathLike) -> Path:
    """Executable sh script that execs the CLI under sandbox-exec (for SDK ``cli_path``)."""
    cli = os.fspath(real_cli)
    prof = os.fspath(profile_path)
    for s in (cli, prof):
        if not s or "\x00" in s or "\n" in s or "\r" in s:
            raise SandboxError(f"unsafe path for wrapper script: {s!r}")
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    body = f"#!/bin/sh\nexec {shlex.quote(SANDBOX_EXEC)} -f {shlex.quote(prof)} {shlex.quote(cli)} \"$@\"\n"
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
