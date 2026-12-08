"""Package-install gate: every NEW dependency an agent adds asks first, with a risk summary.

What it looks at (before the tool runs):
- shell commands: pip / pip3 / `python -m pip` / uv (add, pip install, tool install, uvx, run --with) / poetry add /
  pdm add / pipx, npm / npx / pnpm / yarn / bun / bunx, brew, gem / bundle add, cargo add|install,
  `dotnet add package`, openupm add. Chained (`;`, `&&`, `|`), quoted, env-prefixed, wrapped (sudo, env, xargs ...),
  full-path binaries, `bash -c '...'` and `eval` are all seen. A command that can't be parsed but names a package
  manager asks instead of passing.
- file edits that add dependencies: requirements*.txt, pyproject.toml, package.json, Packages/manifest.json
  (dependencies and scopedRegistries). Edits the gate can't preview (patches, shell writes) ask generically.

A dependency is NEW when its name isn't declared in the project's manifests / lockfiles, so `npm ci`,
`uv sync`, `pip install -r requirements.txt` (unchanged) and reinstalling something already declared never ask.

For each new registry package the registry is asked (through safe_fetch, short timeout, cached): does it exist, when
was it first published, how many downloads, and does the name look like a popular one (edit distance, homoglyphs,
separator swaps, word order). A name that doesn't exist is refused as a likely invented ("slopsquatting") name.
Offline: ask with "couldn't check". com.unity.* packages are trusted.

Hub contract: `await pre_tool_reason(app, sid, name, inp, cwd)` -> (kind, reason) | None, with kind
"package_install" (ask the user) or "package_refuse" (refuse with `reason`, no card). `await gate(...)` does the
asking and returns the refusal text or None. Config (`[package_gate]`, every key optional): see `cfg()`.
"""
from __future__ import annotations

import asyncio
import contextvars
import fnmatch
import glob
import json
import logging
import os
import re
import shlex
import subprocess
import time
import tomllib
import urllib.parse
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("gdw.package_gate")

KIND = "package_install"
REFUSE = "package_refuse"
CLEAN = "package_clean"  # every new package checked and established: Auto mode skips the card
DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "lookups": True,        # ask the registries (existence, age, downloads); off = ask without a risk summary
    "timeout_s": 4.0,
    "young_days": 30,       # first published less than this long ago = flagged
    "low_downloads": 1000,  # fewer weekly downloads than this = flagged
    "allow": [],            # extra package names that never ask (exact, any ecosystem)
}
MAX_LOOKUPS = 12
MAX_FILE = 5_000_000
MAX_SCRIPT = 200_000
CACHE_TTL = 6 * 3600


def cfg(app: Any) -> dict[str, Any]:
    raw = getattr(getattr(app, "config", None), "package_gate", None)
    out = dict(DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            want = DEFAULTS.get(k)
            if k in DEFAULTS and (isinstance(v, type(want)) or (isinstance(want, float) and isinstance(v, int))):
                out[k] = v
    return out


@dataclass(frozen=True)
class Dep:
    eco: str                 # pypi npm crates rubygems nuget homebrew openupm unity
    name: str
    spec: str = ""
    source: str = "registry"  # registry | url | local-archive | custom-registry | tap | scoped-registry
    origin: str = ""          # url / path / registry when source != registry
    cask: bool = False
    runs: bool = False        # executed right away (npx, uvx, dlx)
    scripts: bool = False     # install runs lifecycle scripts (npm family without --ignore-scripts)
    fresh: bool = False       # comes from a file written / changed this turn: never "already declared"

    @property
    def key(self) -> tuple:
        return (self.eco, norm(self.eco, self.name), self.source, self.origin if self.source != "registry" else "")


def norm(eco: str, name: str) -> str:
    n = name.strip().lower()
    return re.sub(r"[-_.]+", "-", n) if eco == "pypi" else n


# --------------------------------------------------------------------------------------- per-call context

_WRITTEN: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar("pg_written", default=frozenset())
_TURN: contextvars.ContextVar[frozenset[str] | None] = contextvars.ContextVar("pg_turn", default=None)


def _abs(path: str, cwd: str | None) -> str:
    p = Path(path).expanduser()
    try:
        return str((p if p.is_absolute() else Path(cwd or ".") / p).resolve())
    except OSError:
        return os.path.normpath(str(p))


def _was_written(path: str, cwd: str | None) -> bool:
    """Does this same command write `path` (so what is on disk now is not what will be read)?"""
    return _abs(path, cwd) in _WRITTEN.get()


def _changed_this_turn(path: str | Path, cwd: str | None = None) -> bool:
    ch = _TURN.get()
    return ch is not None and _abs(str(path), cwd) in ch


def _turn_changes(sid: str) -> frozenset[str] | None:
    """Absolute paths changed since the turn-start snapshot, or None when there is no snapshot to compare with."""
    try:
        from . import test_guard
        from . import turn_snapshots as ts

        st = test_guard.state(sid)
        snap = (st.snapshot_id if st else None) or test_guard._PENDING_SNAPSHOT.get(sid)
        if not snap:
            return None
        root = Path(ts._load(snap)[0]["folder"])
        return frozenset(_abs(str(root / ch["path"]), None) for ch in ts.diff(_APP.get(), snap))
    except Exception:
        log.warning("package_gate: turn snapshot unavailable", exc_info=True)
        return None


_APP: contextvars.ContextVar[Any] = contextvars.ContextVar("pg_app", default=None)


# --------------------------------------------------------------------------------------- option parsing


def _split(args: list[str], value_opts: set[str]) -> tuple[list[str], dict[str, list[str]]]:
    """(positionals, {option: values}). `--k=v` and `-kv` count as a value; flags map to []."""
    pos: list[str] = []
    opts: dict[str, list[str]] = {}
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            pos += args[i + 1:]
            break
        if a.startswith("--"):
            k, eq, v = a.partition("=")
            if eq:
                opts.setdefault(k, []).append(v)
            elif k in value_opts and i + 1 < len(args):
                opts.setdefault(k, []).append(args[i + 1])
                i += 1
            else:
                opts.setdefault(k, [])
        elif a.startswith("-") and len(a) > 1:
            k = a[:2]
            if k in value_opts:
                if len(a) > 2:
                    opts.setdefault(k, []).append(a[2:].lstrip("="))
                elif i + 1 < len(args):
                    opts.setdefault(k, []).append(args[i + 1])
                    i += 1
                else:
                    opts.setdefault(k, [])
            else:
                opts.setdefault(a if a.startswith("--") else k, [])
        else:
            pos.append(a)
        i += 1
    return pos, opts


def _from_verb(pos: list[str], verbs: Any, window: int = 4) -> list[str]:
    """Positionals starting at the subcommand: options before it (global options with values we don't know)
    must not hide `install` (`pip --foo bar install x`)."""
    for k, p in enumerate(pos[:window]):
        if p in verbs:
            return pos[k:]
    return pos


def _opt(opts: dict[str, list[str]], *names: str) -> list[str]:
    return [v for n in names for v in opts.get(n, [])]


def _has(opts: dict[str, list[str]], *names: str) -> bool:
    return any(n in opts for n in names)


_ARCHIVE = (".whl", ".tar.gz", ".tgz", ".zip", ".tar", ".tar.bz2", ".gem", ".crate", ".nupkg")
_URL = re.compile(r"^(?:git\+|hg\+|svn\+|bzr\+)?(?:https?|ssh|git|ftp)://|^git@|^(?:git\+)", re.IGNORECASE)


def _is_local(s: str) -> bool:
    return s in (".", "..") or s.startswith(("./", "../", "/", "~", "file:", "link:", "workspace:", "portal:"))


def _local(eco: str, s: str, name: str = "") -> Dep | None:
    """A local path: `.` / `..` (your own project) is fine; an archive or any other directory runs foreign build
    code (setup.py, a build backend, install scripts), so it is asked about."""
    p = s.removeprefix("file:")
    if p.lower().endswith(_ARCHIVE):
        return Dep(eco, name or os.path.basename(p), source="local-archive", origin=p)
    if p in (".", "..", "./", "../") or p.startswith("workspace:"):
        return None
    return Dep(eco, name or os.path.basename(p.rstrip("/")) or p, source="local-path", origin=p)


# --------------------------------------------------------------------------------------- per-tool parsers

_PYNAME = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(\[[^\]]*\])?\s*")
_SKIP_PY = {"pip", "setuptools", "wheel"}  # tooling upgrades (`pip install -U pip`) never ask


def _pep508(s: str, index: str = "") -> Dep | None:
    s = s.strip()
    if not s or s.startswith("#"):
        return None
    if s.lower().endswith(_ARCHIVE) and not _URL.match(s):
        return _local("pypi", s)
    if _is_local(s) or ("/" in s.split(";")[0].split("@")[0] and not _URL.match(s)):
        return _local("pypi", s)
    if _URL.match(s):
        m = re.search(r"[#&]egg=([A-Za-z0-9._-]+)", s)
        return Dep("pypi", m.group(1) if m else s, source="url", origin=s)
    s = s.split(";", 1)[0].strip()
    m = _PYNAME.match(s)
    if not m:
        return Dep("pypi", s, source="unparsed")
    name, rest = m.group(1), s[m.end():].strip()
    if rest.startswith("@"):
        url = rest[1:].strip()
        return _local("pypi", url, name) if _is_local(url) else Dep("pypi", name, source="url", origin=url)
    if index:
        return Dep("pypi", name, rest, source="custom-registry", origin=index)
    if norm("pypi", name) in _SKIP_PY and not rest.strip("<>=!~ 0123456789."):
        return None
    return Dep("pypi", name, rest)


_PIP_V = {"-r", "--requirement", "-c", "--constraint", "-e", "--editable", "-i", "--index-url", "--extra-index-url",
          "-f", "--find-links", "-t", "--target", "--prefix", "--root", "--python", "--platform", "--abi",
          "--implementation", "--python-version", "--src", "--upgrade-strategy", "--no-binary", "--only-binary",
          "--cache-dir", "--log", "--proxy", "--retries", "--timeout", "--trusted-host", "--report", "-C",
          "--config-settings", "--global-option", "--install-option", "--progress-bar", "--exists-action", "--cert",
          "--client-cert", "--use-feature", "--keyring-provider", "--index", "--default-index", "--group", "--extra",
          "--optional", "--project", "--directory", "--package", "--branch", "--tag", "--rev", "--git", "--marker",
          "--resolution", "--python-platform", "--constraints", "--requirements", "-p", "--with", "--with-requirements",
          "--source", "--from", "-G", "-E", "--extras", "--indexes", "--config-file", "--config", "--index-strategy",
          "--link-mode", "--cache", "--native-tls", "--keyring", "--no-cache-dir-x", "--isolated-x", "--editable-x",
          "--spec", "--pip-args", "--python-preference", "--color", "--allow-insecure-host", "--exclude-newer"}
_INDEX_OPTS = ("-i", "--index-url", "--extra-index-url", "--index", "--default-index", "-f", "--find-links")


def _requirements_file(path: str, cwd: str | None, index: str = "", depth: int = 0) -> list[Dep]:
    """Names a `-r` / `-c` file lists. A file this same command writes, one that doesn't exist (yet), can't be read,
    or changed this turn can't be trusted to be what it was: its names count as new (or ask when unreadable)."""
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = Path(cwd or ".") / p
    if _was_written(path, cwd):
        return [Dep("pypi", f"{path} (written by this same command)", source="unparsed")]
    try:
        if p.stat().st_size > MAX_FILE:
            return [Dep("pypi", f"{path} (too large to read)", source="unparsed")]
        text = p.read_text("utf-8", errors="replace")
    except OSError:
        return [Dep("pypi", f"{path} (can't be read)", source="unparsed")]
    out = parse_requirements(text, index, str(p.parent), depth)
    if _changed_this_turn(p):
        out = [Dep(d.eco, d.name, d.spec, d.source, d.origin, d.cask, d.runs, d.scripts, True) for d in out]
    return out


_REQ_INC = re.compile(r"^(?:-r|-c|--requirement|--constraint)(?:\s+|=)(\S+)")


def parse_requirements(text: str, index: str = "", base: str | None = None, depth: int = 0) -> list[Dep]:
    out: list[Dep] = []
    for raw in text.replace("\\\n", " ").splitlines():
        line = re.sub(r"\s+#.*$", "", raw).strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("-e ", "--editable ")):
            line = line.split(None, 1)[1].strip()
        elif line.startswith("-"):
            m = _REQ_INC.match(line)
            if m and base and depth < 3:  # `-r other.txt` inside a requirements file
                out += _requirements_file(m.group(1), base, index, depth + 1)
            continue  # --index-url ...: options
        d = _pep508(line, index)
        if d:
            out.append(d)
    return out


def _pip(args: list[str], cwd: str | None) -> list[Dep]:
    pos, opts = _split(args, _PIP_V)
    pos = _from_verb(pos, ("install", "add", "download", "wheel"))
    if not pos or pos[0] not in ("install", "add", "download", "wheel"):
        return []
    index = (_opt(opts, *_INDEX_OPTS) or [""])[0]
    out: list[Dep] = []
    for r in _opt(opts, "-r", "--requirement", "--requirements", "--with-requirements", "-c", "--constraint",
                  "--constraints"):
        out += _requirements_file(r, cwd, index)
    for e in _opt(opts, "-e", "--editable"):
        d = _local("pypi", e) if _is_local(e) else _pep508(e)
        if d:
            out.append(d)
    git = _opt(opts, "--git")
    for s in pos[1:]:
        d = _pep508(s, index)
        if d and git and d.source == "registry":
            d = Dep("pypi", d.name, source="url", origin=git[0])
        if d:
            out.append(d)
    return out


_PEP723 = re.compile(r"(?m)^# /// script$\s((?:^#(?: .*)?$\s)+)^# ///$")


def _script_file(path: str, cwd: str | None) -> tuple[str | None, str]:
    """(text of a small script file or None, why it couldn't be read: "" | "written" | "unreadable")."""
    if _was_written(path, cwd):
        return None, "written"
    p = Path(path).expanduser()
    p = p if p.is_absolute() else Path(cwd or ".") / p
    try:
        if not p.is_file() or p.stat().st_size > MAX_SCRIPT:
            return None, "unreadable"
        data = p.read_bytes()
    except OSError:
        return None, "unreadable"
    return (None, "unreadable") if b"\0" in data[:4096] else (data.decode("utf-8", errors="replace"), "")


def _no_comments(text: str) -> str:
    """A script without its comment lines (a `#` would swallow the rest of the line-joined command)."""
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def _inline_script_deps(text: str, index: str) -> list[Dep]:
    """Dependencies of a PEP 723 `# /// script` block (what `uv run script.py` installs)."""
    out: list[Dep] = []
    for m in _PEP723.finditer(text):
        body = "\n".join(ln[2:] if ln.startswith("# ") else ln[1:] for ln in m.group(1).splitlines())
        try:
            doc = tomllib.loads(body)
        except tomllib.TOMLDecodeError:
            return [Dep("pypi", "inline script metadata (doesn't parse)", source="unparsed")]
        for x in doc.get("dependencies") or []:
            d = _pep508(x, index) if isinstance(x, str) else None
            if d:
                out.append(Dep(d.eco, d.name, d.spec, d.source, d.origin, runs=True))
    return out


def _uv(args: list[str], cwd: str | None, prog: str) -> list[Dep]:
    pos, opts = _split(args, _PIP_V)
    if prog == "uv":
        pos = _from_verb(pos, ("run", "pip", "add", "tool", "sync", "lock"))
    out: list[Dep] = []
    index = (_opt(opts, *_INDEX_OPTS) or [""])[0]
    out += [d for e in _opt(opts, "-e", "--editable", "--with-editable")
            for d in [(_local("pypi", e) if _is_local(e) else _pep508(e))] if d]
    if prog == "uv" and pos[:1] == ["run"] or _opt(opts, "--script"):
        scripts = _opt(opts, "--script") or [a for a in pos[1:2] if a.lower().endswith(".py")]
        for sc in scripts:
            text, why = _script_file(sc, cwd)
            if text is not None:
                out += _inline_script_deps(text, index)
            elif why == "written":
                out.append(Dep("pypi", f"{sc} (script written by this same command)", source="unparsed"))
    for w in _opt(opts, "--with"):
        out += [d for d in (_pep508(x.strip(), index) for x in w.split(",")) if d]
    for r in _opt(opts, "--with-requirements"):
        out += _requirements_file(r, cwd, index)
    if prog == "uvx" or (pos[:2] == ["tool", "run"]) or pos[:1] == ["tool"] and pos[1:2] == ["install"]:
        rest = pos[2:] if prog == "uv" else pos
        frm = _opt(opts, "--from")
        names = frm or rest[:1]
        runs = prog == "uvx" or pos[1:2] == ["run"]
        for s in names:
            d = _pep508(s, index)
            if d:
                out.append(Dep(d.eco, d.name, d.spec, d.source, d.origin, runs=runs))
        return out
    if pos[:1] == ["pip"]:
        return out + _pip(args[args.index("pip") + 1:], cwd)
    if pos[:1] == ["add"]:
        return out + _pip(["add", *[a for a in args[args.index("add") + 1:]]], cwd)
    return out


def _poetry(args: list[str], cwd: str | None) -> list[Dep]:
    pos, opts = _split(args, _PIP_V)
    pos = _from_verb(pos, ("add", "self"))
    if pos[:2] == ["self", "add"]:
        return [Dep("pypi", s, source="unverified", origin=s) for s in pos[2:]] or \
            [Dep("pypi", "self add", source="unverified", origin="self add")]
    if not pos or pos[0] != "add":
        return []
    out: list[Dep] = []
    for e in _opt(opts, "-e", "--editable", "--path"):
        d = _local("pypi", e) if _is_local(e) else _pep508(e)
        out.append(d or Dep("pypi", e, source="local-archive", origin=e))
    for s in pos[1:]:
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)@(?!\s*(?:git\+|https?:|file:))", s)  # poetry's name@^1.2
        d = Dep("pypi", m.group(1), s[m.end():]) if m else _pep508(s)
        if d and not (m and norm("pypi", d.name) in _SKIP_PY):
            out.append(d)
    return out


def _pipx(args: list[str], cwd: str | None) -> list[Dep]:
    pos, opts = _split(args, _PIP_V)
    pos = _from_verb(pos, ("install", "run", "inject", "install-all", "runpip"))
    if not pos or pos[0] not in ("install", "run", "inject", "install-all", "runpip"):
        return []
    names = _opt(opts, "--spec") or pos[1:2 if pos[0] == "run" else None]
    if pos[0] == "runpip":
        return [Dep("pypi", "pipx runpip", source="unverified", origin="runpip")]
    if _opt(opts, "-e", "--editable") or _has(opts, "--editable", "-e"):
        return [Dep("pypi", s, source="local-archive", origin=s) for s in (names or ["editable"])]
    if pos[0] == "inject":
        names = pos[2:]
    return [Dep(d.eco, d.name, d.spec, d.source, d.origin, runs=pos[0] == "run")
            for d in (_pep508(s) for s in names) if d]


_NPM_V = {"--registry", "--prefix", "-C", "--workspace", "-w", "--tag", "--userconfig", "--cache", "--loglevel",
          "--otp", "--scope", "--omit", "--include", "--install-strategy", "--before", "--filter", "-F", "--dir",
          "--cwd", "--package", "-p", "--call", "-c", "--global-folder", "--modules-folder", "--network-concurrency",
          "--use-yarn-cache", "--config", "--proxy", "--https-proxy", "--cafile", "--globalconfig", "--npmrc",
          "--fetch-retries", "--noproxy", "--cert", "--key", "--ca", "--script-shell", "--store-dir", "--cwd-x"}
_NPM_ADD = {"install", "i", "add", "in", "ins", "inst", "insta", "instal", "isnt", "isnta", "isntal", "isntall",
            "install-test", "it", "a"}
_NPMNAME = re.compile(r"^(@[A-Za-z0-9~._-]+/)?[A-Za-z0-9~][A-Za-z0-9~._-]*")
_GH_SHORT = re.compile(r"^[\w.-]+/[\w.-]+(?:#.*)?$")


def _npm_spec(s: str, registry: str = "", **kw: Any) -> Dep | None:
    if _is_local(s):
        return _local("npm", s)
    if _URL.match(s) or re.match(r"^(?:github|gitlab|bitbucket|gist):", s) or (_GH_SHORT.match(s) and not s.startswith("@")):
        return Dep("npm", s, source="url", origin=s, **kw)
    s = s.removeprefix("npm:")
    m = _NPMNAME.match(s)
    if not m:
        return Dep("npm", s, source="unparsed")
    name, rest = m.group(0), s[m.end():]
    if registry:
        return Dep("npm", name, rest.lstrip("@"), source="custom-registry", origin=registry, **kw)
    return Dep("npm", name, rest.lstrip("@"), **kw)


def _npmfam(prog: str, args: list[str], cwd: str | None) -> list[Dep]:
    pos, opts = _split(args, _NPM_V)
    registry = (_opt(opts, "--registry") or [""])[0]
    if registry.rstrip("/") in ("https://registry.npmjs.org", "https://registry.yarnpkg.com"):
        registry = ""
    scripts = not _has(opts, "--ignore-scripts")

    def mk(specs: list[str], runs: bool = False) -> list[Dep]:
        out = []
        for s in specs:
            d = _npm_spec(s, registry)
            if d:
                out.append(Dep(d.eco, d.name, d.spec, d.source, d.origin, runs=runs, scripts=scripts and not runs))
        return out
    if prog in ("npx", "bunx"):
        if _has(opts, "--no-install", "--no"):
            return []
        pk = _opt(opts, "-p", "--package")
        first = pos[:1]
        if not pk and first and _local_bin(first[0], cwd):
            return []
        return mk(pk or first, runs=True)
    pos = _from_verb(pos, _NPM_ADD | {"create", "init", "dlx", "x", "exec", "global"}) if prog != "yarn" else pos
    if not pos:
        return []
    verb, rest = pos[0], pos[1:]
    if prog == "yarn" and verb == "global" and rest[:1] == ["add"]:
        verb, rest = "add", rest[1:]
    if verb in ("create", "init") and prog in ("npm", "pnpm", "yarn", "bun") and rest and (
            verb == "create" or prog == "npm"):
        # `npm create vite` / `npm init foo` / `pnpm create` / `yarn create` download and run create-<name>
        first = rest[0]
        if _is_local(first) or _URL.match(first):
            return mk([first], runs=True)
        if first.startswith("@"):
            scope, _, sub = first.partition("/")
            first = f"{scope}/create" + (f"-{sub}" if sub else "")
        else:
            first = "create-" + first.removeprefix("npm:")
        return mk([first], runs=True)
    if verb in ("dlx", "x", "exec") and prog in ("pnpm", "yarn", "bun", "npm"):
        if verb == "x" and prog in ("pnpm", "yarn"):
            return []
        if verb == "exec" and prog not in ("npm",):
            return []
        pk = _opt(opts, "--package", "-p")
        return mk(pk or rest[:1], runs=True)
    if verb in _NPM_ADD or (prog == "yarn" and verb == "add"):
        if prog == "yarn" and verb != "add":
            return []
        return mk(rest)
    return []


def _local_bin(name: str, cwd: str | None) -> bool:
    d = Path(cwd or ".").resolve()
    for p in [d, *list(d.parents)[:4]]:
        if (p / "node_modules" / ".bin" / os.path.basename(name)).exists():
            return True
        if (p / ".git").exists():
            break
    return False


def _brew(args: list[str]) -> list[Dep]:
    pos, opts = _split(args, set())
    if not pos or pos[0] not in ("install", "tap"):
        return []
    cask = _has(opts, "--cask", "--casks")
    out = []
    for s in pos[1:]:
        if pos[0] == "tap" or s.count("/") >= 1 or _URL.match(s) or _is_local(s):
            if _is_local(s) and not s.endswith(".rb"):
                continue
            out.append(Dep("homebrew", s, source="tap" if "/" in s and not _URL.match(s) else "url", origin=s))
        else:
            out.append(Dep("homebrew", s, cask=cask))
    return out


_GEM_V = {"-v", "--version", "-i", "--install-dir", "-n", "--bindir", "--source", "-s", "-P", "--platform", "-p",
          "--http-proxy", "--config-file", "--build-root", "--git", "--branch", "--github", "--path", "--group",
          "--require"}


def _gem(prog: str, args: list[str]) -> list[Dep]:
    pos, opts = _split(args, _GEM_V)
    pos = _from_verb(pos, ("install", "i", "add"))
    if not pos or pos[0] not in (("install", "i") if prog == "gem" else ("add",)):
        return []
    src = _opt(opts, "--source", "-s", "--git", "--github")
    out = []
    for s in pos[1:]:
        if _is_local(s) or s.endswith(".gem"):
            d = _local("rubygems", s)
            if d:
                out.append(d)
        elif src:
            out.append(Dep("rubygems", s, source="custom-registry", origin=src[0]))
        else:
            out.append(Dep("rubygems", s))
    return out


_CARGO_V = {"-F", "--features", "--rename", "-p", "--package", "--manifest-path", "--registry", "--git", "--branch",
            "--tag", "--rev", "--path", "--target", "--version", "--root", "--bin", "--example", "--profile", "-j",
            "--jobs", "--index", "--target-dir", "--color", "--config", "-Z"}


def _cargo(args: list[str]) -> list[Dep]:
    args = [a for a in args if not re.fullmatch(r"\+[\w.-]+", a)]  # `cargo +nightly add x`
    pos, opts = _split(args, _CARGO_V)
    pos = _from_verb(pos, ("add", "install"))
    if not pos or pos[0] not in ("add", "install"):
        return []
    if _opt(opts, "--path"):
        return [Dep("crates", s.split("@", 1)[0], source="local-archive", origin=_opt(opts, "--path")[0])
                for s in (pos[1:] or ["path"])]
    git = _opt(opts, "--git")
    reg = _opt(opts, "--registry", "--index")
    out = []
    for s in pos[1:]:
        name = s.split("@", 1)[0]
        if git:
            out.append(Dep("crates", name, source="url", origin=git[0]))
        elif reg:
            out.append(Dep("crates", name, source="custom-registry", origin=reg[0]))
        else:
            out.append(Dep("crates", name))
    return out


def _dotnet(args: list[str]) -> list[Dep]:
    pos, opts = _split(args, {"-v", "--version", "-f", "--framework", "-s", "--source", "--package-directory", "-n",
                              "--tool-path", "--add-source", "--configfile"})
    src = _opt(opts, "-s", "--source", "--add-source")
    if len(pos) >= 3 and pos[0] == "add" and "package" in pos[1:3]:
        names = pos[pos.index("package", 1) + 1:][:1]
    elif len(pos) >= 3 and pos[:2] == ["tool", "install"]:
        names = pos[2:3]
    else:
        return []
    return [Dep("nuget", n, source="custom-registry" if src else "registry", origin=src[0] if src else "") for n in names]


_DENO_REMOTE = re.compile(r"^(?:https?://|npm:|jsr:|git\+|git@)", re.IGNORECASE)


def _deno(args: list[str]) -> list[Dep]:
    """`deno add|install|run|cache|eval` of a URL, npm: or jsr: spec fetches and runs foreign code."""
    pos, _ = _split(args, {"--config", "-c", "--import-map", "--lock", "--cert", "--location", "--reload", "-r",
                           "--name", "-n", "--root", "--env-file", "--env"})
    pos = _from_verb(pos, ("add", "install", "run", "cache", "eval", "x", "serve", "test"))
    if not pos or pos[0] not in ("add", "install", "run", "cache", "eval", "x", "serve", "test"):
        return []
    return [Dep("deno", s, source="unverified", origin=s) for s in pos[1:] if _DENO_REMOTE.match(s)]


def _nuget(args: list[str]) -> list[Dep]:
    low = [a.lower() for a in args]
    if not args or low[0] not in ("install", "restore", "update"):
        return []
    src = ""
    for k, a in enumerate(low):
        if a in ("-source", "-s", "-configfile") and k + 1 < len(args):
            src = args[k + 1]
    names = [a for a in args[1:2] if not a.startswith("-")]
    if src:
        return [Dep("nuget", n or "packages", source="custom-registry", origin=src) for n in (names or [""])]
    return [Dep("nuget", n) for n in names]


def _openupm(args: list[str]) -> list[Dep]:
    pos, opts = _split(args, {"-r", "--registry", "-c", "--chdir"})
    if not pos or pos[0] != "add":
        return []
    reg = _opt(opts, "-r", "--registry")
    out = []
    for s in pos[1:]:
        name = s.split("@", 1)[0]
        if name.startswith("com.unity.") and not reg:
            continue
        out.append(Dep("openupm", name, source="custom-registry" if reg else "registry", origin=reg[0] if reg else ""))
    return out


_REMOTE_GO = re.compile(r"^(?:[\w-]+\.)+[a-z]{2,}/", re.IGNORECASE)


def _go(args: list[str]) -> list[Dep]:
    """`go install|get|run host/mod@v` fetches and builds foreign code: the gate can't look it up, so it asks."""
    pos, _ = _split(args, {"-C", "-o", "-p", "-tags", "-ldflags", "-gcflags", "-mod", "-modfile"})
    if not pos or pos[0] not in ("install", "get", "run", "tool"):
        return []
    return [Dep("go", s, source="unverified", origin=s) for s in pos[1:] if _REMOTE_GO.match(s) or "@" in s]


def _other(prog: str, args: list[str]) -> list[Dep]:
    """conda / mamba / composer / pub: ecosystems with no registry lookup; any named package asks."""
    pos, _ = _split(args, {"-n", "--name", "-c", "--channel", "-p", "--prefix", "-f", "--file", "--dev"})
    if prog in ("conda", "mamba", "micromamba"):
        verbs = ("install", "create", "update")
    elif prog == "composer":
        pos = pos[1:] if pos[:1] == ["global"] else pos
        verbs = ("require", "install", "create-project")
    else:  # dart / flutter / pub
        if prog != "pub" and pos[:1] != ["pub"]:
            return []
        pos = pos[1:] if pos[:1] == ["pub"] else pos
        verbs = ("add", "global")
    if not pos or pos[0] not in verbs:
        return []
    return [Dep(prog, s, source="unverified", origin=s) for s in pos[1:] if not s.startswith(("-", "./"))]


# --------------------------------------------------------------------------------------- command parsing

_WRAPPERS = {"nohup", "time", "exec", "command", "caffeinate", "env", "sudo", "arch", "doas", "xargs", "nice",
             "stdbuf", "setsid", "builtin", "noglob", "unbuffer", "chronic", "ionice", "unshare", "corepack"}
_RUNNERS = {"mise", "rtx", "asdf", "volta", "nix", "fnm", "proto"}  # `mise exec -- npm i x`, `volta run npm i x`
_WRAP_VALUE = {"-u", "-g", "-n", "-C", "-p", "-h", "-U", "-I", "-L", "-P", "-a", "-s", "-S", "-t", "-D", "-R", "-r"}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "ash"}
_MANAGERS = {"pip", "pipx", "uv", "uvx", "poetry", "pdm", "npm", "npx", "pnpm", "pnpx", "yarn", "bun", "bunx", "brew",
             "gem", "bundle", "cargo", "dotnet", "openupm", "openupm-cli", "go", "conda", "mamba", "micromamba",
             "composer", "pub", "corepack", "deno", "nuget"}
_VERBS = {"install", "add", "i", "dlx", "x", "exec", "tap", "run", "tool", "create", "init", "get", "require"}
_RUN_VERBS = {"run", "run-script", "rum", "urn", "test", "t", "tst", "start", "stop", "restart"}


def _prog(tok: str) -> str:
    b = os.path.basename(tok.strip("`")).lower()
    b = re.sub(r"\.(exe|cmd|bat)$", "", b)
    m = re.match(r"^(python|pip|py|pypy)[\d.]*$", b)
    return m.group(1) if m else b


def _clean(seg: list[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for t in seg:
        if skip:
            skip = False
            continue
        t = t.strip("`")
        if re.match(r"^\d*[<>]", t) or t in ("<<<", "<<", "<<-"):
            skip = re.fullmatch(r"\d*(?:>>?|<|<<<?|>&|&>|>\||<<-?)", t) is not None
            continue
        if t:
            out.append(t)
    return out


def _cmd_start(seg: list[str]) -> int | None:
    i, prev_wrap = 0, False
    while i < len(seg):
        t = seg[i]
        if prev_wrap and t in _WRAP_VALUE:
            i += 2
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or t.startswith("-"):
            i += 1
        elif _prog(t) in _WRAPPERS:
            prev_wrap = True
            i += 1
        elif _prog(t) in ("timeout", "gtimeout"):
            i += 1
            while i < len(seg) and seg[i].startswith("-"):
                i += 1
            i += 1
        else:
            return i
    return None


def _parse_args(prog: str, args: list[str], cwd: str | None) -> list[Dep]:
    if prog in ("pip", "pip3"):
        return _pip(args, cwd)
    if prog in ("python", "py", "pypy"):
        i = 0
        while i < len(args) and args[i].startswith("-") and args[i] != "-m" and not args[i].startswith("-m"):
            i += 2 if args[i] in ("-X", "-W", "--check-hash-based-pycs") else 1  # -I -E -s -S -u -B -O -X dev -W x
        rest = args[i:]
        if rest[:1] and rest[0].startswith("-m") and len(rest[0]) > 2:
            rest = ["-m", rest[0][2:], *rest[1:]]
        if len(rest) >= 2 and rest[0] == "-m" and rest[1] in ("pip", "uv", "pipx", "poetry", "pdm", "easy_install"):
            return _parse_args(rest[1], rest[2:], cwd)
        if rest[:2] == ["setup.py", "install"] or rest[:2] == ["setup.py", "develop"]:
            return [Dep("pypi", "setup.py", source="local-archive", origin="setup.py")]
        return []
    if prog in ("easy_install", "pipenv") and args[:1] in (["install"], [] if prog == "easy_install" else ["install"]):
        return _pip(["install", *args[1:]], cwd) if prog == "pipenv" else _pip(["install", *args], cwd)
    if prog == "easy_install":
        return _pip(["install", *args], cwd)
    if prog in ("uv", "uvx"):
        return _uv(args, cwd, prog)
    if prog in ("poetry", "pdm"):
        return _poetry(args, cwd)
    if prog == "pipx":
        return _pipx(args, cwd)
    if prog in ("npm", "npx", "pnpm", "pnpx", "yarn", "bun", "bunx"):
        return _npmfam("npx" if prog in ("npx", "pnpx") else prog, args, cwd)
    if prog == "brew":
        return _brew(args)
    if prog in ("gem", "bundle"):
        return _gem(prog, args)
    if prog == "cargo":
        return _cargo(args)
    if prog == "dotnet":
        return _dotnet(args)
    if prog in ("openupm", "openupm-cli"):
        return _openupm(args)
    if prog == "go":
        return _go(args)
    if prog == "deno":
        return _deno(args)
    if prog == "nuget":
        return _nuget(args)
    if prog in ("conda", "mamba", "micromamba", "composer", "pub", "dart", "flutter"):
        return _other(prog, args)
    return []


def _script_deps(prog: str, args: list[str], cwd: str | None, depth: int) -> tuple[list[Dep], list[str]]:
    """`npm|pnpm|yarn|bun run <script>` (and test/start): read package.json's scripts (with their pre/post hooks) and
    analyse the script text like any command, recursively."""
    pos, opts = _split(args, _NPM_V)
    if not pos or _has(opts, "--prefix", "-C", "--cwd", "-w", "--workspace", "--filter", "-F", "--dir"):
        return [], []
    verb, name = pos[0], pos[1] if len(pos) > 1 else ""
    if verb in ("run", "run-script", "rum", "urn"):
        pass
    elif verb in _RUN_VERBS and prog in ("npm", "pnpm", "yarn", "bun"):
        name = {"t": "test", "tst": "test"}.get(verb, verb)
    elif prog == "yarn" and re.fullmatch(r"[\w:.-]+", verb):
        name = verb  # `yarn build` runs the script of that name (when there is one)
    else:
        return [], []
    if not name:
        return [], []
    text, _ = _script_file("package.json", cwd)
    try:
        scripts = (json.loads(text).get("scripts") or {}) if text else {}
    except (ValueError, AttributeError):
        return [], ["package.json doesn't parse, so its scripts can't be checked"]
    if not isinstance(scripts, dict):
        return [], []
    deps: list[Dep] = []
    notes: list[str] = []
    for n in (f"pre{name}", name, f"post{name}"):
        body = scripts.get(n)
        if isinstance(body, str) and body.strip():
            if depth >= 3:
                return deps, notes + [f"package.json script '{n}' nests too deep to check"]
            d, nt = _parse(body, cwd, depth + 1)
            deps += d
            notes += nt
    return deps, notes


def _script_path_deps(tok: str, args: list[str], prog: str, cwd: str | None, depth: int) -> tuple[list[Dep], list[str]] | None:
    """`./setup.sh` / `sh setup.sh`: a small script file is analysed like any command; None when `tok` isn't one."""
    if prog in _SHELLS:
        file = next((a for a in args if not a.startswith("-")), "")
    elif tok.startswith(("./", "../", "/")) and re.search(r"\.(?:sh|bash|zsh|command)$", tok):
        file = tok
    else:
        return None
    if not file:
        return None
    text, why = _script_file(file, cwd)
    if why == "written":
        return [], [f"{file} is written by this same command and then run, so its installs can't be checked"]
    if text is None or depth >= 3:
        return [], []
    return _parse(_no_comments(text), cwd, depth + 1)


_PIPE_SHELL = re.compile(r"(?:^|[\s;&|(])(?:sh|bash|zsh|dash|ksh|source|\.)\s+(?:-\w+\s+)*<\(\s*(?:curl|wget)\b|"
                         r"(?:sh|bash|zsh|dash|ksh)\s+(?:-\w+\s+)*-\w*c\w*\s+[\"']?\$\(\s*(?:curl|wget)\b|"
                         r"(?:sh|bash|zsh|dash|ksh)\s+(?:-\w+\s+)*-\w*c\w*\s+[\"']?`\s*(?:curl|wget)\b")


def _pipelines_into_shell(command: str) -> list[list[str]]:
    """The producer segment of every `producer | sh|bash|zsh ...` (a shell reading its script from stdin)."""
    from .tool_hints import _newlines_to_semicolons

    try:
        lex = shlex.shlex(_newlines_to_semicolons(command), posix=True, punctuation_chars=";&|()")
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return []
    out: list[list[str]] = []
    seg: list[str] = []
    prev: list[str] | None = None  # the segment before a single `|`
    for t in [*toks, ";"]:
        if t == "|":
            prev, seg = _clean(seg), []
        elif t and set(t) <= set(";&|()"):
            cur = _clean(seg)
            i = _cmd_start(cur) if cur else None
            if prev is not None and i is not None and _prog(cur[i]) in _SHELLS and not any(
                    re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a) for a in cur[i + 1:]):
                out.append(prev)
            prev, seg = None, []
        else:
            seg.append(t)
    return out


def _pipe_deps(producer: list[str], cwd: str | None, depth: int) -> tuple[list[Dep], list[str]]:
    """What a pipe into a shell runs: the text of `echo` / `printf` / `cat file` is analysed; anything else
    (a download, another program's output) can't be, so it asks."""
    i = _cmd_start(producer) if producer else None
    prog = _prog(producer[i]) if i is not None else ""
    args = producer[i + 1:] if i is not None else []
    if prog in ("echo", "printf") and depth < 3:
        return _parse(" ".join(a for a in args if not a.startswith("-")).replace("\\n", "\n"), cwd, depth + 1)
    if prog == "cat" and args and depth < 3:
        d: list[Dep] = []
        n: list[str] = []
        for f in args:
            text, _ = _script_file(f, cwd)
            if text is None:
                n.append(f"{f} is piped into a shell and can't be read, so its installs can't be checked")
            else:
                dd, nn = _parse(_no_comments(text), cwd, depth + 1)
                d += dd
                n += nn
        return d, n
    what = " ".join(producer)[:100]
    return [], [(f"`{what}` is piped into a shell: whatever it prints runs unreviewed (curl | sh style installers "
                 "install software the gate can't see)")]


def parse_command(command: str, cwd: str | None = None, _depth: int = 0) -> tuple[list[Dep], list[str]]:
    """(dependencies the command would add or run, notes about parts that couldn't be understood)."""
    w = frozenset(_abs(x, cwd) for x in shell_write_words(command) if x and not x.startswith("-"))
    tok = _WRITTEN.set(w)
    try:
        return _parse(command, cwd, _depth)
    finally:
        _WRITTEN.reset(tok)


# `<tool> run|exec <command>`: the command after the verb runs as given (red team rt07 F4)
_TOOL_RUNNERS = {"uv", "poetry", "pdm", "hatch", "pipx", "bundle", "pnpm", "yarn", "xcrun", "rye", "pipenv"}
_RUNNER_VERBS = {"run", "exec"}
_RUN_VALUE_OPTS = {"--with", "--python", "-p", "--from", "--project", "--directory", "--env-file", "--group",
                   "--extra", "-e", "--package", "--spec"}


def _runner_cmd(prog: str, args: list[str]) -> int | None:
    """Index where the wrapped command starts in `uv run [opts] CMD ...` (also `uv tool run`), or None."""
    i = 0
    if prog == "uv" and args[:2] == ["tool", "run"]:
        i = 2
    elif prog == "xcrun":
        i = 0
    elif args[:1] and args[0] in _RUNNER_VERBS:
        i = 1
    else:
        return None
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "--":
            i += 1
            break
        i += 2 if args[i] in _RUN_VALUE_OPTS else 1
    if i >= len(args):
        return None
    if prog in ("pnpm", "yarn") and args[0] == "run" and not _prog(args[i]) in _MANAGERS:
        return None  # `yarn run build`: a package.json script (handled by _script_deps)
    return i if _prog(args[i]) in _MANAGERS | {"python", "py", "pypy", "pip", "easy_install", "pipenv"} else None


_SHELL_KEYWORDS = re.compile(r"(^|[;&|\n(]\s*)(?:(?:if|then|else|elif|do|while|until|!|\{|time\s+-p|command\s+-p|"
                             r"timeout\s+(?:-[sk]\s+\S+\s+)*\S+|for\s+\w+\s+in\s+[^;]*;\s*do)\s+)+")


_CONFIG_KEYS = re.compile(r"registry|proxy|index|source|script-shell|cafile|cert|ca\b|mirror|repositor|userconfig|"
                          r"globalconfig|prefix|shell", re.IGNORECASE)


def _config_redirect(prog: str, args: list[str]) -> bool:
    """`npm config set registry x`, `npm set registry x`, `pip config set global.index-url x`, `yarn config set`."""
    if prog not in ("npm", "pnpm", "yarn", "pip", "pip3", "uv", "cargo", "poetry", "pdm", "bun"):
        return False
    a = [x for x in args if not x.startswith("-")]
    if a[:2] and a[0] in ("config", "set") and (a[0] == "set" or a[1] in ("set", "edit", "delete", "unset", "add")):
        return a[0] == "set" and prog in ("npm", "pnpm") or a[0] == "config" and (
            a[1] in ("edit",) or any(_CONFIG_KEYS.search(x) for x in a[2:]))
    return False


def _parse(command: str, cwd: str | None, _depth: int) -> tuple[list[Dep], list[str]]:
    from .tool_hints import _segments

    deps: list[Dep] = []
    notes: list[str] = []
    if not command.strip():
        return deps, notes
    if _PIPE_SHELL.search(command):
        notes.append("a downloaded script is run through a shell (`sh <(curl ...)`, `bash -c \"$(curl ...)\"`): "
                     "it installs software the gate can't see")
    for producer in _pipelines_into_shell(command) if _depth < 4 else []:
        d, n = _pipe_deps(producer, cwd, _depth)
        deps += d
        notes += n
    for sub in re.findall(r"`([^`]+)`|\$\(([^()]+)\)", re.sub(r"'[^']*'", "''", command)) if _depth < 3 else []:
        d, n = _parse(sub[0] or sub[1], cwd, _depth + 1)
        deps += d
        notes += n
    command = _SHELL_KEYWORDS.sub(lambda m: m.group(1), command)  # `if x; then pip install y; fi`, `{ ...; }`
    for body in re.findall(r"""\b(?:ba|z|da|k)?sh\s+<<<\s*(?:'([^']*)'|"([^"]*)")""", command) if _depth < 3 else []:
        d, n = _parse(body[0] or body[1], cwd, _depth + 1)  # bash <<< 'pip install x'
        deps += d
        notes += n
    segs = _segments(command)
    if not segs:
        if re.search(r"\b(?:" + "|".join(sorted(_MANAGERS)) + r")\b", command) and re.search(
                r"\b(?:install|add|dlx|tap|exec|i|x|run)\b", command):
            notes.append("a command that names a package manager but can't be parsed")
        return deps, notes
    for seg in segs:
        seg = _clean(seg)
        i = _cmd_start(seg)
        if i is None:
            continue
        tok, args = seg[i], seg[i + 1:]
        prog = _prog(tok)
        if "$" in tok:
            if any(a in _VERBS for a in args[:3]):
                notes.append(f"`{tok}` runs a package manager through a variable")
            continue
        if prog in _SHELLS and _depth < 3:
            for j, a in enumerate(args):
                if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a) and j + 1 < len(args):
                    d, n = _parse(args[j + 1], cwd, _depth + 1)
                    deps += d
                    notes += n
                    break
            else:  # `sh setup.sh`
                if (r := _script_path_deps(tok, args, prog, cwd, _depth)) is not None:
                    deps += r[0]
                    notes += r[1]
            continue
        if prog == "eval" and _depth < 3:
            d, n = _parse(" ".join(args), cwd, _depth + 1)
            deps += d
            notes += n
            continue
        if _config_redirect(prog, args):
            notes.append(f"`{prog} config` changes where later installs come from (registry, proxy, index, scripts)")
        if prog in _TOOL_RUNNERS and _depth < 3 and (k := _runner_cmd(prog, args)) is not None:
            d, n = _parse(shlex.join(args[k:]), cwd, _depth + 1)  # `uv run pip install x`, `poetry run pip ...`
            deps += d
            notes += n  # and the runner's own options below (uv run --with x)
        if prog in _RUNNERS and _depth < 3 and any(a in ("exec", "run", "x", "shell") for a in args[:2]):
            rest = args[next(k for k, a in enumerate(args) if a in ("exec", "run", "x", "shell")) + 1:]
            rest = rest[rest.index("--") + 1:] if "--" in rest else rest
            if prog == "nix" and rest[:1] != ["--"]:
                notes.append("`nix run` builds and runs a package from a flake the gate can't look up")
            elif rest:
                d, n = _parse(shlex.join(rest), cwd, _depth + 1)
                deps += d
                notes += n
            continue
        if prog == "find" and _depth < 3 and any(a in ("-exec", "-execdir", "-ok", "-okdir") for a in args):
            k = next(k for k, a in enumerate(args) if a in ("-exec", "-execdir", "-ok", "-okdir"))
            sub = [a for a in args[k + 1:]]
            end = next((m for m, a in enumerate(sub) if a in (";", "+", "\\;")), len(sub))
            d, n = _parse(shlex.join(sub[:end]), cwd, _depth + 1)
            deps += d
            notes += n
            if any(x.split("/")[-1] in _MANAGERS for x in sub[:1]):
                notes.append("find -exec supplies the package names at run time")
            continue
        if prog in ("npm", "pnpm", "yarn", "bun") and _depth < 3:
            d, n = _script_deps(prog, args, cwd, _depth)
            deps += d
            notes += n
        elif (prog not in _MANAGERS and _depth < 3 and tok.startswith(("./", "../", "/"))
              and (r := _script_path_deps(tok, args, prog, cwd, _depth)) is not None):
            deps += r[0]
            notes += r[1]
        found = _parse_args(prog, args, cwd)
        deps += found
        if any(os.path.basename(t).lower() == "xargs" for t in seg[:i]) and (
                prog in _MANAGERS and any(a in _VERBS for a in args[:3])):
            notes.append("xargs supplies the package names at run time, so they can't be checked")
    return deps, notes


# --------------------------------------------------------------------------------------- project manifests

_PY_TABLES = ("dependencies", "dev-dependencies")


def _toml(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"invalid TOML: {e}") from e


def _toml_requirement_deps(doc: dict) -> list[Dep]:
    out: list[Dep] = []

    def lst(items: Any) -> None:
        for s in items if isinstance(items, list) else []:
            if isinstance(s, str):
                d = _pep508(s)
                if d:
                    out.append(d)

    proj = doc.get("project") or {}
    lst(proj.get("dependencies"))
    for v in (proj.get("optional-dependencies") or {}).values():
        lst(v)
    for v in (doc.get("dependency-groups") or {}).values():
        lst(v)
    lst((doc.get("build-system") or {}).get("requires"))
    uv = (doc.get("tool") or {}).get("uv") or {}
    lst(uv.get("dev-dependencies"))
    poetry = (doc.get("tool") or {}).get("poetry") or {}
    tables = [poetry.get(t) for t in _PY_TABLES] + [g.get("dependencies") for g in (poetry.get("group") or {}).values()
                                                    if isinstance(g, dict)]
    for tb in tables:
        for name, val in (tb or {}).items():
            if name.lower() == "python":
                continue
            if isinstance(val, dict) and (val.get("git") or val.get("url")):
                out.append(Dep("pypi", name, source="url", origin=str(val.get("git") or val.get("url"))))
            elif isinstance(val, dict) and val.get("path"):
                continue
            else:
                out.append(Dep("pypi", name, str(val.get("version", "")) if isinstance(val, dict) else str(val)))
    return out


def _package_json_deps(text: str) -> list[Dep]:
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise ValueError(f"invalid JSON: {e}") from e
    out: list[Dep] = []
    for sec in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        for name, spec in (doc.get(sec) or {}).items() if isinstance(doc, dict) else []:
            spec = str(spec)
            if spec.startswith(("file:", "link:", "workspace:", "portal:")) or _is_local(spec):
                continue
            if spec.startswith("npm:"):
                d = _npm_spec(spec)
            elif _URL.match(spec) or re.match(r"^(?:github|gitlab|bitbucket|gist):", spec) or (
                    _GH_SHORT.match(spec) and not spec.startswith("@")):
                d = Dep("npm", name, source="url", origin=spec)
            else:
                d = Dep("npm", name, spec)
            if d:
                out.append(d)
    return out


def _unity_manifest_deps(text: str) -> list[Dep]:
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise ValueError(f"invalid JSON: {e}") from e
    out: list[Dep] = []
    if not isinstance(doc, dict):
        return out
    for name, ver in (doc.get("dependencies") or {}).items():
        ver = str(ver)
        if ver.startswith("file:"):
            continue
        if _URL.match(ver):
            out.append(Dep("unity", name, source="url", origin=ver))
        else:
            out.append(Dep("unity", name, ver))
    for r in doc.get("scopedRegistries") or []:
        if isinstance(r, dict):
            url = str(r.get("url") or "")
            out.append(Dep("unity", url or str(r.get("name")), ",".join(map(str, r.get("scopes") or [])),
                           source="scoped-registry", origin=url))
    return out


def file_kind(path: str) -> str | None:
    p = path.replace("\\", "/")
    base = p.rsplit("/", 1)[-1].lower()
    if "/node_modules/" in "/" + p:
        return None
    if re.fullmatch(r"requirements[\w.-]*\.(?:txt|in)|constraints[\w.-]*\.txt", base):
        return "requirements"
    if base == "pyproject.toml":
        return "pyproject"
    if base == "package.json":
        return "package_json"
    if base == "manifest.json" and p.lower().endswith("packages/manifest.json"):
        return "unity_manifest"
    if base in LOCKFILES:
        return "lockfile"
    return None


# Lockfiles: `npm ci` / `uv sync` / `yarn --frozen-lockfile` install exactly what they list, so writing one adds
# dependencies as surely as editing the manifest does.
LOCKFILES = {"package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml", "uv.lock", "poetry.lock",
             "pipfile.lock", "packages-lock.json", "cargo.lock", "gemfile.lock", "bun.lock", "bun.lockb", "pdm.lock"}
# Manifests an agent can write without a card of their own: only trusted while unchanged this turn.
SOFT_MANIFESTS = {"cargo.toml", "gemfile", "brewfile"}


def lock_names(low: str, text: str) -> tuple[str, set[str]]:
    """(ecosystem, names a lockfile lists). Raises ValueError for a JSON lockfile that doesn't parse."""
    if low in ("uv.lock", "poetry.lock", "pdm.lock"):
        return "pypi", set(re.findall(r'(?m)^name = "([^"]+)"', text))
    if low in ("package-lock.json", "npm-shrinkwrap.json"):
        doc = json.loads(text)
        pk = (doc.get("packages") or {}) if isinstance(doc, dict) else {}
        names = {k.split("node_modules/")[-1] for k in pk if "node_modules/" in k}
        deps = (doc.get("dependencies") or {}) if isinstance(doc, dict) else {}
        return "npm", names | set(deps)
    if low == "yarn.lock":
        return "npm", set(re.findall(r'(?m)^"?(@?[^@\s",:]+)@', text))
    if low == "pnpm-lock.yaml":
        return "npm", set(re.findall(r"(?m)^\s+/?'?(@?[\w.-]+(?:/[\w.-]+)?)@[^\s:']+'?:", text))
    if low == "pipfile.lock":
        doc = json.loads(text)
        return "pypi", {k.lower() for sec in ("default", "develop") for k in ((doc.get(sec) or {}) if isinstance(doc, dict) else {})}
    if low == "cargo.lock":
        return "crates", set(re.findall(r'(?m)^name = "([^"]+)"', text))
    if low == "gemfile.lock":
        return "rubygems", set(re.findall(r"(?m)^ {4}([A-Za-z0-9_.-]+) \(", text))
    if low == "packages-lock.json":
        doc = json.loads(text)
        return "unity", set((doc.get("dependencies") or {}) if isinstance(doc, dict) else {})
    return "", set()


def deps_in_text(kind: str, text: str) -> list[Dep]:
    """Raises ValueError when the file can't be parsed."""
    if kind == "requirements":
        return parse_requirements(text)
    if kind == "pyproject":
        return _toml_requirement_deps(_toml(text))
    if kind == "package_json":
        return _package_json_deps(text)
    if kind == "unity_manifest":
        return _unity_manifest_deps(text)
    return []


def _read(p: Path) -> str | None:
    try:
        if p.stat().st_size > MAX_FILE:
            return None
        return p.read_text("utf-8", errors="replace")
    except OSError:
        return None


def _git_clean(f: Path) -> bool:
    """Is `f` tracked and identical to HEAD? (False when git can't say.)"""
    try:
        base = ["git", "-C", str(f.parent), "--no-optional-locks"]
        tracked = subprocess.run([*base, "ls-files", "--error-unmatch", f.name], capture_output=True, timeout=10,
                                 check=False)
        diff = subprocess.run([*base, "diff", "--quiet", "HEAD", "--", f.name], capture_output=True, timeout=10,
                              check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return tracked.returncode == 0 and diff.returncode == 0


def _trusted_source(f: Path) -> bool:
    """May names in this lockfile / soft manifest count as already declared? Not when it changed this turn (against
    the turn snapshot), and a lockfile with no snapshot is trusted only when git says it is unmodified: an agent can
    write these without a card, so a forged one must not make a new name look old."""
    if _changed_this_turn(f):
        return False
    if _TURN.get() is not None:
        return True
    return _git_clean(f) if f.name.lower() in LOCKFILES else True


def declared(cwd: str | None) -> dict[str, set[str]]:
    """Names already declared by the project's manifests and lockfiles, per ecosystem (normalised). Lockfiles and
    manifests an agent can write unnoticed only count while unchanged this turn (see `_trusted_source`)."""
    out: dict[str, set[str]] = {}

    def add(eco: str, names: Any) -> None:
        out.setdefault(eco, set()).update(norm(eco, n) for n in names)

    d = Path(cwd or ".").resolve()
    roots = [d]
    for p in list(d.parents)[:4]:
        roots.append(p)
        if (p / ".git").exists():
            break
    if (d / ".git").exists():
        roots = [d]
    for root in roots:
        try:
            files = [f for f in root.iterdir() if f.is_file()]
        except OSError:
            continue
        for f in files:
            kind = file_kind(f.name)
            low = f.name.lower()
            soft = low in SOFT_MANIFESTS or low.endswith(".csproj")
            text = _read(f) if (kind in ("requirements", "pyproject", "package_json") or low in LOCKFILES or soft) \
                else None
            if text is None or ((low in LOCKFILES or soft) and not _trusted_source(f)):
                continue
            try:
                if kind in ("requirements", "pyproject", "package_json"):
                    for dep in deps_in_text(kind, text):
                        add(dep.eco, [dep.name])
                elif low in LOCKFILES:
                    eco, names = lock_names(low, text)
                    if eco != "unity":
                        add(eco, names)
                elif low == "cargo.toml":
                    doc = _toml(text)
                    for tb in ("dependencies", "dev-dependencies", "build-dependencies"):
                        add("crates", (doc.get(tb) or {}).keys())
                        add("crates", ((doc.get("workspace") or {}).get(tb) or {}).keys())
                elif low == "gemfile":
                    add("rubygems", re.findall(r"""(?m)^\s*gem\s+['"]([^'"]+)['"]""", text))
                elif low == "brewfile":
                    add("homebrew", re.findall(r"""(?m)^\s*(?:brew|cask)\s+['"]([^'"]+)['"]""", text))
                elif low.endswith(".csproj"):
                    add("nuget", re.findall(r'PackageReference\s+Include="([^"]+)"', text))
            except (ValueError, AttributeError):
                continue
        mf = _read(root / "Packages" / "manifest.json")
        if mf:
            try:
                add("unity", [x.name for x in _unity_manifest_deps(mf) if x.source != "scoped-registry"])
                add("openupm", [x.name for x in _unity_manifest_deps(mf) if x.source != "scoped-registry"])
            except ValueError:
                pass
    return out


# --------------------------------------------------------------------------------------- similarity

_POP: dict[str, set[str]] | None = None


def popular() -> dict[str, set[str]]:
    global _POP
    if _POP is None:
        try:
            raw = json.loads(Path(__file__).with_name("package_gate_popular.json").read_text("utf-8"))
            _POP = {k: {norm(k, x) for x in v} for k, v in raw.items()}
        except (OSError, ValueError):
            log.warning("package_gate: popular list unreadable", exc_info=True)
            _POP = {}
    return _POP


_GLYPH = str.maketrans({"0": "o", "1": "l", "i": "l", "5": "s", "3": "e", "$": "s", "@": "a", "ı": "l", "ο": "o",
                        "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x", "у": "y"})


def _fold(n: str) -> str:
    return re.sub(r"[-_.]", "", n.translate(_GLYPH).replace("rn", "m").replace("vv", "w"))


def _distance(a: str, b: str, cap: int) -> int:
    """Edit distance (insert, delete, substitute, swap of neighbours); cap + 1 once it exceeds `cap`."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    rows = [list(range(len(b) + 1))]
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            v = min(rows[-1][j] + 1, cur[j - 1] + 1, rows[-1][j - 1] + (ca != cb))
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                v = min(v, rows[-2][j - 2] + 1)
            cur.append(v)
        if min(cur) > cap:
            return cap + 1
        rows.append(cur)
    return rows[-1][-1]


def lookalikes(eco: str, name: str) -> list[str]:
    """Popular packages this name could be a typo / disguise of (empty for a popular name itself)."""
    pop = popular().get(eco, set())
    n = norm(eco, name)
    if n in pop:
        return []
    out: list[str] = []
    toks = sorted(re.split(r"[-_.]", n))
    bare = n.split("/")[-1] if n.startswith("@") else n
    for p in sorted(pop):
        pb = p.split("/")[-1] if p.startswith("@") else p
        cap = 1 if len(p) < 9 else 2
        why = None
        if len(p) >= 4 and re.sub(r"[-_.]", "", n) == re.sub(r"[-_.]", "", p):
            why = "separator swap"
        elif len(p) >= 4 and _fold(n) == _fold(p):
            why = "look-alike characters"
        elif len(p) > 3 and toks == sorted(re.split(r"[-_.]", p)) and len(toks) > 1:
            why = "word order swapped"
        elif len(p) >= 4 and _distance(n, p, cap) <= cap:
            why = "one or two characters away"
        elif len(p) >= 5 and bare != pb and (bare.replace("-", "") == pb + "s" or
                                              re.fullmatch(re.escape(pb) + r"[-_.]?(?:js|py|lib|pkg|official|v2)", bare)):
            why = "popular name plus a suffix"
        if why:
            out.append(f"'{p}' ({why})")
        if len(out) >= 3:
            break
    return out


# --------------------------------------------------------------------------------------- registry lookups


@dataclass
class Info:
    exists: bool | None            # None: couldn't check
    first: datetime | None = None
    weekly: int | None = None
    extra: str = ""


_CACHE: dict[tuple[str, str, bool], tuple[float, Info]] = {}


class _Offline(Exception):
    pass


async def _get(url: str, timeout: float) -> tuple[int, Any]:
    """(status, parsed JSON or None). Raises _Offline when the registry can't be reached."""
    import httpx

    from ..safe_fetch import UnsafeURL, safe_fetch

    try:
        r = await asyncio.wait_for(safe_fetch(
            url, max_bytes=6_000_000, timeout=timeout, schemes=("https",), user_agent="GameDevWorkstation-package-gate",
            headers={"Accept": "application/json"}), timeout + 2)
    except (TimeoutError, UnsafeURL, httpx.HTTPError, ValueError, OSError) as e:
        raise _Offline(str(e)) from e
    try:
        data = json.loads(r.content)
    except ValueError:
        data = None
    return r.status, data


def _when(s: Any) -> datetime | None:
    try:
        d = datetime.fromisoformat(str(s))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except ValueError:
        return None


def _q(name: str) -> str:
    return urllib.parse.quote(name, safe="@")


async def _lookup_uncached(eco: str, name: str, cask: bool, t: float) -> Info:
    if eco == "unity":
        eco = "openupm"
    if eco == "pypi":
        st, d = await _get(f"https://pypi.org/pypi/{_q(name)}/json", t)
        if st == 404:
            return Info(False)
        if st != 200:
            return Info(None)
        first = None
        if isinstance(d, dict):
            ups = [_when(f.get("upload_time_iso_8601")) for fs in (d.get("releases") or {}).values()
                   for f in fs if isinstance(f, dict)]
            ups = [u for u in ups if u]
            first = min(ups) if ups else None
        weekly = None
        try:
            st2, d2 = await _get(f"https://pypistats.org/api/packages/{_q(name.lower())}/recent", t)
            if st2 == 200 and isinstance(d2, dict):
                weekly = int((d2.get("data") or {}).get("last_week"))
        except (_Offline, TypeError, ValueError):
            pass
        return Info(True, first, weekly)
    if eco in ("npm", "openupm"):
        base = "https://registry.npmjs.org/" if eco == "npm" else "https://package.openupm.com/"
        st, d = await _get(base + _q(name), t)
        if st == 404:
            return Info(False)
        if st != 200:
            return Info(None)
        first = _when((d.get("time") or {}).get("created")) if isinstance(d, dict) and isinstance(d.get("time"), dict) \
            else None
        weekly = None
        if eco == "npm":
            try:
                st2, d2 = await _get(f"https://api.npmjs.org/downloads/point/last-week/{name}", t)
                if st2 == 200 and isinstance(d2, dict):
                    weekly = int(d2.get("downloads"))
            except (_Offline, TypeError, ValueError):
                pass
        return Info(True, first, weekly)
    if eco == "crates":
        st, d = await _get(f"https://crates.io/api/v1/crates/{_q(name)}", t)
        if st == 404:
            return Info(False)
        if st != 200 or not isinstance(d, dict):
            return Info(None)
        c = d.get("crate") or {}
        rd = c.get("recent_downloads")
        return Info(True, _when(c.get("created_at")), int(rd) // 13 if isinstance(rd, int) else None)
    if eco == "rubygems":
        st, d = await _get(f"https://rubygems.org/api/v1/gems/{_q(name)}.json", t)
        if st == 404:
            return Info(False)
        if st != 200 or not isinstance(d, dict):
            return Info(None)
        first = None
        try:
            st2, d2 = await _get(f"https://rubygems.org/api/v1/versions/{_q(name)}.json", t)
            if st2 == 200 and isinstance(d2, list):
                ds = [_when(v.get("created_at")) for v in d2 if isinstance(v, dict)]
                first = min([x for x in ds if x], default=None)
        except _Offline:
            pass
        return Info(True, first, None, f"{d.get('downloads', 0):,} downloads in total")
    if eco == "nuget":
        st, d = await _get(f"https://api.nuget.org/v3-flatcontainer/{_q(name.lower())}/index.json", t)
        if st == 404:
            return Info(False)
        if st != 200:
            return Info(None)
        extra = ""
        try:
            st2, d2 = await _get(f"https://azuresearch-usnc.nuget.org/query?q=packageid:{_q(name)}&take=1", t)
            rows = d2.get("data") if st2 == 200 and isinstance(d2, dict) else None
            if rows:
                extra = f"{rows[0].get('totalDownloads', 0):,} downloads in total"
        except _Offline:
            pass
        return Info(True, None, None, extra)
    if eco == "homebrew":
        for kind in (("cask",) if cask else ("formula", "cask")):
            st, d = await _get(f"https://formulae.brew.sh/api/{kind}/{_q(name)}.json", t)
            if st == 200 and isinstance(d, dict):
                a = d.get("analytics") or {}
                n30 = (a.get("install_on_request") or a.get("install") or {}).get("30d") if kind == "formula" else \
                    (a.get("install") or {}).get("30d")
                n30 = next(iter(n30.values()), None) if isinstance(n30, dict) else n30
                return Info(True, None, int(n30) * 7 // 30 if isinstance(n30, int) else None, f"a {kind}")
            if st not in (404,):
                return Info(None)
        return Info(False)
    return Info(None)


async def lookup(eco: str, name: str, cask: bool = False, timeout: float = 4.0) -> Info:
    key = (eco, norm(eco, name), cask)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    try:
        info = await _lookup_uncached(eco, name, cask, timeout)
    except _Offline:
        return Info(None)
    except Exception:
        log.warning("package_gate: lookup failed for %s/%s", eco, name, exc_info=True)
        return Info(None)
    if info.exists is not None:
        if len(_CACHE) > 500:
            _CACHE.clear()
        _CACHE[key] = (time.time(), info)
    return info


# --------------------------------------------------------------------------------------- assessment

_REGISTRY = {"pypi": "PyPI", "npm": "npm", "crates": "crates.io", "rubygems": "RubyGems", "nuget": "NuGet",
             "homebrew": "Homebrew", "openupm": "OpenUPM", "unity": "OpenUPM"}


def _age(d: datetime) -> str:
    days = (datetime.now(UTC) - d).days
    return "today" if days <= 0 else f"{days} day{'s' if days != 1 else ''} ago" if days < 90 else \
        f"{days // 30} months ago" if days < 700 else f"{days // 365} years ago"


def _label(d: Dep) -> str:
    plain = d.spec and d.source == "registry" and re.fullmatch(r"[\w.^~<>=*-]+", d.spec)
    return f"{d.name}@{d.spec}" if plain else d.name


def _trusted(d: Dep) -> bool:
    return d.eco in ("unity", "openupm") and d.name.startswith("com.unity.") and d.source == "registry"


async def assess(deps: list[Dep], c: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """(refusals, risk lines, suggestions) for new dependencies."""
    refusals: list[str] = []
    lines: list[str] = []
    tips: list[str] = []
    pop = popular()
    todo: list[tuple[Dep, bool]] = []
    for d in deps:
        if d.source == "registry" and norm(d.eco, d.name) in pop.get(d.eco, set()):
            lines.append(f"- {_label(d)} ({d.eco}): a well-known package, exact name.")
        elif d.source == "registry" and c["lookups"] and len(todo) < MAX_LOOKUPS:
            todo.append((d, True))
        elif d.source == "registry":
            lines.append(f"- {_label(d)} ({d.eco}): not checked (lookups are off or too many packages).")
        else:
            todo.append((d, False))
    infos = await asyncio.gather(*[lookup(d.eco, d.name, d.cask, float(c["timeout_s"])) if go else asyncio.sleep(0)
                                   for d, go in todo])
    for (d, go), info in zip(todo, infos):
        if not go:
            what = {"url": "a local or URL source (a URL / VCS, not a registry)",
                    "local-archive": "a local or URL source (a local archive file)",
                    "local-path": "a local or URL source (a local directory whose build scripts run)",
                    "unverified": "a package from an ecosystem the gate can't look up (Go, conda, composer, pub)",
                    "custom-registry": "from a non-default registry", "tap": "from a third-party tap",
                    "scoped-registry": "a new scoped registry (it can serve any package under its scopes)",
                    "unparsed": "a spec the gate couldn't read"}.get(d.source, d.source)
            lines.append(f"- {_label(d)} ({d.eco}): {what}" + (f": {d.origin[:120]}" if d.origin else "")
                         + (f" (scopes: {d.spec[:100]})" if d.source == "scoped-registry" and d.spec else "")
                         + ". Nothing to check it against: review the source.")
            continue
        sims = lookalikes(d.eco, d.name)
        flags: list[str] = []
        if info.exists is False:
            if d.eco == "unity":
                lines.append(f"- {_label(d)} (Unity): not on OpenUPM; fine if a registry listed in the manifest "
                             "serves it, otherwise check the name.")
                continue
            hint = f" Did you mean {sims[0]}?" if sims else ""
            refusals.append(f"'{d.name}' doesn't exist on {_REGISTRY[d.eco]}.{hint}")
            continue
        if info.exists is None:
            lines.append(f"- {_label(d)} ({d.eco}): couldn't check {_REGISTRY[d.eco]} (offline or timed out), so "
                         "it may not exist." + (f" Looks like {', '.join(sims)}." if sims else ""))
            continue
        bits = [f"exists on {_REGISTRY[d.eco]}"]
        if info.first:
            bits.append(f"first published {_age(info.first)}")
            if (datetime.now(UTC) - info.first).days < int(c["young_days"]):
                flags.append("very new")
        if info.weekly is not None:
            bits.append(f"~{info.weekly:,} downloads/week")
            if info.weekly < int(c["low_downloads"]):
                flags.append("few downloads")
        if info.extra:
            bits.append(info.extra)
        if sims:
            bits.append(f"name looks like {', '.join(sims)}")
            flags.append("possible typosquat")
        lines.append(f"- {_label(d)} ({d.eco}): {'; '.join(bits)}." + (f" RISK: {', '.join(flags)}." if flags else ""))
    if any(d.scripts for d in deps):
        tips.append("npm-style installs run package install scripts (arbitrary code): add --ignore-scripts.")
    if any(d.runs for d in deps):
        tips.append("npx / dlx / uvx run the package immediately, with your permissions.")
    return refusals, lines, tips


# --------------------------------------------------------------------------------------- tool inputs

_CMD_KEYS = ("command", "cmd", "shell_command", "script")
_PATH_KEYS = ("file_path", "path", "notebook_path", "filepath", "filename", "file")


def commands(inp: dict) -> list[str]:
    out: list[str] = []
    for k in _CMD_KEYS:
        v = inp.get(k)
        if isinstance(v, list) and v and all(isinstance(x, str) for x in v):
            if len(v) >= 3 and _prog(v[0]) in _SHELLS and re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", v[1]):
                v = v[-1]
            else:
                v = shlex.join(v)
        if isinstance(v, str) and v.strip():
            out.append(v)
    return out


def edit_result(inp: dict, target: str, cwd: str | None, before: str | None) -> str | None:
    """The text `target` will have after this Write / Edit / MultiEdit / write_file / edit_file call, or None
    when the input isn't one of those shapes (a patch, a shell write ...)."""
    given = [inp.get(k) for k in _PATH_KEYS if isinstance(inp.get(k), str)]
    if not given or not any(_same(g, target, cwd) for g in given):
        return None
    if isinstance(inp.get("content"), str):
        return inp["content"]
    edits = inp.get("edits") if isinstance(inp.get("edits"), list) else [inp]
    text = before
    for e in edits:
        if not isinstance(e, dict):
            return None
        old = e.get("old_string", e.get("old"))
        new = e.get("new_string", e.get("new"))
        if not isinstance(old, str) or not isinstance(new, str) or text is None:
            return None
        if old not in text:
            return None
        text = text.replace(old, new) if e.get("replace_all") else text.replace(old, new, 1)
    return text if edits else None


def _same(a: str, b: str, cwd: str | None) -> bool:
    def r(p: str) -> str:
        q = Path(p).expanduser()
        return os.path.normpath(str(q if q.is_absolute() else Path(cwd or ".") / q))
    return r(a) == r(b)


_WRITERS = {"tee", "cp", "mv", "install", "ed", "ex", "truncate", "dd", "ln", "rsync", "rm", "unlink", "patch", "curl",
            "wget", "python", "node", "ruby", "perl", "php", "deno", "bun", "awk", "gawk", "sponge", "touch"}
_GIT_WRITES = {"apply", "checkout", "restore", "reset", "stash", "merge", "rebase", "cherry-pick", "am", "pull", "revert",
               "mv", "rm", "clean", "switch"}


def shell_write_words(command: str, depth: int = 0) -> list[str]:
    """Words of a shell command that may be files it writes: redirect targets, the words of a segment whose program
    writes (tee, cp, mv, sed -i, perl, python ... , git checkout|restore|apply ...). Reading programs (cat, grep,
    pip install -r file ...) contribute none. Unparseable: every word."""
    from .tool_hints import _segments

    cmd = re.sub(r"\$\{?PWD\}?", ".", command)
    segs = _segments(cmd)
    if not segs and cmd.strip():
        return re.findall(r"[^\s'\"`;&|<>()=]+", cmd)
    out: list[str] = []
    interp = False  # an interpreter or a shell reading stdin: its program text may name the file it writes
    for seg in segs:
        for i, t in enumerate(seg):
            m = re.match(r"^\d*>>?\|?(.*)$", t)
            if m:
                out.append(m.group(1) or (seg[i + 1] if i + 1 < len(seg) else ""))
        i = _cmd_start(_clean(seg))
        seg = _clean(seg)
        if i is None:
            continue
        prog, args = _prog(seg[i]), seg[i + 1:]
        interp = interp or prog in _INTERPRETERS or (prog in _SHELLS and not any(
            re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a) for a in args))
        if prog in _SHELLS or prog == "eval":
            script = next((args[j + 1] for j, a in enumerate(args[:-1]) if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", a)),
                          " ".join(args) if prog == "eval" else "")
            out += shell_write_words(script, depth + 1) if script and depth < 3 else []
        elif prog in ("sed", "gsed", "perl"):
            if any(re.match(r"^-[A-Za-z]*i|^--in-place", a) for a in args):
                out += args
        elif prog in _WRITERS or (prog == "git" and any(a in _GIT_WRITES for a in args[:3])):
            out += args
        elif prog in ("npm", "pnpm", "yarn") and args[:1] == ["pkg"]:
            out.append("package.json")
    out = [w for w in out if w]
    if interp:  # `python3 - <<EOF ... open('Packages/manifest.json','w') ... EOF`: the program is a heredoc body
        out += _NAMED.findall(cmd)
    return out + [m for w in out for m in _NAMED.findall(w) if m != w]


_INTERPRETERS = {"python", "py", "pypy", "node", "ruby", "perl", "php", "deno", "bun", "awk", "gawk", "osascript", "lua"}
_NAMED = re.compile(r"[\w./~-]*(?:requirements[\w.-]*\.(?:txt|in)|pyproject\.toml|package\.json|manifest\.json|"
                    r"packages-lock\.json|ProjectVersion\.txt|package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|"
                    r"pnpm-lock\.yaml|uv\.lock|poetry\.lock|pipfile\.lock|cargo\.lock|gemfile\.lock|bun\.lockb?|"
                    r"pdm\.lock)", re.IGNORECASE)

_GUARDED_NAMES = ("manifest.json", "packages-lock.json", "ProjectVersion.txt", "package.json", "pyproject.toml",
                  "requirements.txt", *sorted(LOCKFILES))


def expand_globs(words: list[str], root: Path | str | None) -> list[str]:
    """A word with a wildcard stands for every file it matches (shell expansion happens after the gate looks), so
    add real matches under `root` plus every guarded file name the pattern could spell (`Packages/m*.json`)."""
    out: list[str] = []
    base = Path(root or ".")
    for w in words:
        out.append(w)
        if not re.search(r"[*?\[]", w) or len(out) > 4000:
            continue
        pat = w if os.path.isabs(w) else str(base / w)
        try:
            out += [m for m, _ in zip(glob.glob(os.path.expanduser(pat), recursive=True), range(200))]
        except (OSError, ValueError):
            pass
        head, _, tail = w.replace("\\", "/").rpartition("/")
        out += [f"{head}/{n}" if head else n for n in _GUARDED_NAMES if fnmatch.fnmatchcase(n.lower(), tail.lower())]
    return out


def _targets(name: str, inp: dict, cwd: str | None) -> list[str]:
    """Paths this tool call may write (file edits and patches via test_guard; shell commands via shell_write_words)."""
    from .test_guard import harness_write_targets

    root = Path(cwd or ".")
    rest = {k: v for k, v in inp.items() if k not in _CMD_KEYS}
    out = harness_write_targets(name, rest, root) if rest else []
    for cmd in commands(inp):
        out += [str(root / w) if not os.path.isabs(w) else w for w in expand_globs(shell_write_words(cmd), root)]
    return list(dict.fromkeys(out))


_PKG_TOOL = re.compile(r"package", re.IGNORECASE)
_ADD_ACTIONS = {"add", "install", "add_package", "install_package", "embed", "import", "add_git", "add_from_git",
                "add_from_disk", "add_from_tarball", "resolve_add", "update", "upgrade"}
_PKG_KEYS = ("package", "package_name", "packageName", "package_id", "packageId", "name", "id", "identifier",
             "package_identifier", "url", "git_url", "gitUrl", "path", "tarball", "source")


def _mcp_package_deps(name: str, inp: dict) -> tuple[list[Dep], list[str]]:
    """A package-manager tool of an MCP server (`manage_packages`, `add_package` ...) asked to add a package."""
    base = name.rsplit("__", 1)[-1]
    if "__" not in name and not name.lower().startswith("mcp") or not _PKG_TOOL.search(base):
        return [], []
    action = str(inp.get("action") or inp.get("operation") or inp.get("command") or inp.get("op") or "").lower()
    if action:
        if action.replace("-", "_") not in _ADD_ACTIONS:
            return [], []
    elif not re.search(r"(?:add|install|embed|import)", base, re.IGNORECASE):
        return [], []
    given = [str(inp[k]) for k in _PKG_KEYS if isinstance(inp.get(k), (str, int)) and str(inp.get(k)).strip()]
    pkgs = [x.strip() for g in given[:1] for x in re.split(r"[,\n]", g) if x.strip()]
    ver = str(inp.get("version") or inp.get("packageVersion") or "")
    if not pkgs:
        return [], [f"{base} adds a Unity package the gate can't identify"]
    out: list[Dep] = []
    for x in pkgs:
        if _URL.match(x) or _is_local(x) or "/" in x:
            out.append(Dep("unity", x, source="url", origin=x))
        else:
            name_, _, v = x.partition("@")
            out.append(Dep("unity", name_, v or ver))
    return out, []


def _file_deps(name: str, inp: dict, cwd: str | None) -> tuple[list[Dep], list[str]]:
    deps, notes = _mcp_package_deps(name, inp)
    for t in _targets(name, inp, cwd):
        kind = file_kind(t)
        if not kind:
            continue
        p = Path(t)
        before = _read(p) if p.exists() else ""
        after = edit_result(inp, t, cwd, before)
        short = p.name if kind != "unity_manifest" else "Packages/manifest.json"
        if after is None:
            notes.append(f"{short} is changed in a way the gate can't preview (patch or shell write)")
            continue
        if kind == "lockfile":
            if before is not None and after == before:
                continue
            try:
                names = lock_names(p.name.lower(), after)[1] - (lock_names(p.name.lower(), before)[1] if before else set())
            except ValueError:
                names = set()
            notes.append(f"{short} is a lockfile: `npm ci` / `uv sync` / `bundle install` install exactly what it lists"
                         + (f" (new: {', '.join(sorted(names)[:8])}{', ...' if len(names) > 8 else ''})" if names else ""))
            continue
        try:
            old = {x.key for x in deps_in_text(kind, before or "")} if before else set()
            new = deps_in_text(kind, after)
        except ValueError as e:
            notes.append(f"{short} would not parse ({e}); its dependencies can't be checked")
            continue
        deps += [x for x in new if x.key not in old]
    return deps, notes


# --------------------------------------------------------------------------------------- the check


async def pre_tool_reason(app: Any, sid: str, name: str, inp: dict | None, cwd: Path | str | None = None
                          ) -> tuple[str, str] | None:
    """(kind, reason) when this tool call adds a new dependency: kind "package_install" asks the user with `reason`
    as the risk summary, kind "package_refuse" means refuse with `reason` (a package that doesn't exist).
    None when nothing is added. Never raises: an error becomes an ask."""
    c = cfg(app)
    if not c["enabled"]:
        return None
    inp = inp if isinstance(inp, dict) else {}
    cwd_s = str(cwd) if cwd else None
    toks = (_APP.set(app), _TURN.set(_turn_changes(sid) if sid else None))
    try:
        return await _pre_tool_reason(c, sid, name, inp, cwd_s)
    finally:
        _APP.reset(toks[0])
        _TURN.reset(toks[1])


# Anything in an install command that can change WHERE a package comes from. Such a command is never "clean"
# (Auto would install it without a card): the registry check looked up the name on the public registry, not on
# the source the command actually uses (red team rt07: PIP_INDEX_URL=..., pipx --index-url, -e ./evil, git+...).
_SOURCE_VARS = re.compile(
    r"(?:^|[\s;&|(`])(?:export\s+)?(?:PIP_(?:INDEX_URL|EXTRA_INDEX_URL|FIND_LINKS|TRUSTED_HOST|CONFIG_FILE|NO_INDEX)"
    r"|UV_(?:INDEX_URL|EXTRA_INDEX_URL|INDEX|DEFAULT_INDEX|FIND_LINKS|CONFIG_FILE|INDEX_STRATEGY)|POETRY_\w*REPOSITOR\w*"
    r"|PDM_\w*SOURCE\w*|(?:npm|NPM)_CONFIG_(?:REGISTRY|USERCONFIG|GLOBALCONFIG)|(?:npm|NPM)_CONFIG_@[\w-]+:REGISTRY"
    r"|YARN_(?:REGISTRY|NPM_REGISTRY_SERVER|RC_FILENAME)|BUN_CONFIG_REGISTRY|PNPM_\w*REGISTRY\w*|GEM_(?:SOURCE|HOST)"
    r"|BUNDLE_\w*(?:MIRROR|SOURCE)\w*|HOMEBREW_(?:BOTTLE_DOMAIN|API_DOMAIN|ARTIFACT_DOMAIN|BREW_GIT_REMOTE|CORE_GIT_REMOTE)"
    r"|CARGO_(?:REGISTRIES_\w+|HOME|REGISTRY_\w+|SOURCE_\w+)|NUGET_\w*SOURCE\w*|GOPROXY|GONOSUMDB|GOFLAGS|GOPRIVATE"
    r"|GONOSUMCHECK|GOINSECURE|RUBYOPT|RUBYLIB|NODE_OPTIONS|NODE_PATH|PYTHONPATH|PYTHONSTARTUP|PYTHONHOME"
    r"|PIP_(?:PROXY|CERT|CLIENT_CERT|PRE|REQUIRE_VIRTUALENV|PYTHON|\w*INDEX\w*)|UV_\w*(?:PROXY|CERT|CONFIG|INDEX)\w*"
    r"|HTTPS?_PROXY|ALL_PROXY|NPM_CONFIG_\w*(?:PROXY|CAFILE|SCRIPT_SHELL|CERT)\w*|npm_config_\w*(?:proxy|cafile|script_shell)\w*"
    r"|CARGO_NET_\w+|CARGO_BUILD_RUSTC\w*|RUSTC_WRAPPER|BUNDLE_GEMFILE|DENO_\w*|SSL_CERT_FILE|REQUESTS_CA_BUNDLE|CURL_CA_BUNDLE)=")
_SOURCE_OPTS = re.compile(
    r"(?:^|\s)(?:--(?:index-url|extra-index-url|find-links|trusted-host|index|default-index|registry|source|"
    r"sources|path|git|branch|tag|rev|editable|no-index|config-file|userconfig|pip-args|spec|from|url|repo|"
    r"repository|mirror|insecure|config|proxy|https-proxy|cert|cafile|client-cert|python|globalconfig|npmrc|"
    r"script-shell|configfile|keyring-provider|allow-insecure-host)\b|-[Ss]ource\b|(?:^|\s)-[Ss]\s|-[eif](?:\s|$)|-[eif]\S)")
_SOURCE_TOKENS = re.compile(r"(?:\bcargo\s+\+[\w.-]+|(?:\bnpm|\bpnpm|\byarn|\bpip3?|\buv|\bpoetry|\bpdm|\bcargo)\s+(?:config|set)\b[^\n;&|]*"
                            r"(?:registry|proxy|index|source|script-shell)|://|\bgit\+|\bgit@|\bfile:|\blink:|\bportal:|\bworkspace:|\bnpm:|"
                            r"(?:^|[\s=@])\.{0,2}/|(?:^|\s)~/|\.(?:whl|tar\.gz|tgz|zip|gem|nupkg)\b)")


def source_redirected(cmds: list[str]) -> bool:
    return any(_SOURCE_VARS.search(c) or _SOURCE_OPTS.search(c) or _SOURCE_TOKENS.search(c) for c in cmds)


async def _pre_tool_reason(c: dict[str, Any], sid: str, name: str, inp: dict, cwd_s: str | None
                           ) -> tuple[str, str] | None:
    try:
        deps: list[Dep] = []
        notes: list[str] = []
        cmds = commands(inp)
        for cmd in cmds:
            d, n = parse_command(cmd, cwd_s)
            deps += d
            notes += n
        fd, fn = _file_deps(name, inp, cwd_s)
        deps += fd
        notes += fn
        if not deps and not notes:
            return None
        known = declared(cwd_s)
        allow = {str(x).lower() for x in c["allow"]}
        new: dict[tuple, Dep] = {}
        for d in deps:
            if (d.source == "registry" and not d.fresh and (norm(d.eco, d.name) in known.get(d.eco, set())
                                                            or _trusted(d))
                    or d.source == "registry" and _trusted(d) or d.name.lower() in allow):
                continue
            new.setdefault(d.key, d)
        if not new and not notes:
            return None
        refusals, lines, tips = await assess(list(new.values()), c)
        if refusals:
            return (REFUSE, "Refused: " + " ".join(refusals) + " A package name that doesn't exist is usually one the "
                    "model invented (\"slopsquatting\"): anyone can register it later with malware inside. Check "
                    "the spelling, or ask the user which package they mean.")
        clean = bool(new) and not notes and not tips and not source_redirected(cmds) and all(
            d.source == "registry" and not d.origin for d in new.values()) and all(
            ("a well-known package" in ln or ("exists on" in ln and "RISK" not in ln and "first published" in ln
                                               and "downloads/week" in ln)) for ln in lines)
        head = f"{len(new)} new dependenc{'y' if len(new) == 1 else 'ies'} would be added" if new else \
            "This may add dependencies"
        text = [head + ":"] + lines + [f"- {n}." for n in notes] + [f"Tip: {t}" for t in tips]
        if cmds:
            text.append("Command: " + cmds[0][:300])
        return (CLEAN if clean else KIND, "\n".join(text))
    except Exception:
        log.warning("package_gate: check failed", exc_info=True)
        return (KIND, "The package gate couldn't check this tool call, so it asks to be safe.")


async def gate(app: Any, sid: str, name: str, inp: dict | None, cwd: Path | str | None = None) -> str | None:
    """pre_tool_reason + the approval card. Returns the refusal text, or None when the call may go on."""
    res = await pre_tool_reason(app, sid, name, inp, cwd)
    if res is None:
        return None
    kind, reason = res
    if kind == REFUSE:
        return reason
    if kind == CLEAN:
        # Every new package was looked up and is established (exists, not brand new, normal downloads, no lookalike,
        # default registry): Auto mode installs it without a card, the other modes still ask.
        try:
            mode = (app.store.get(sid) or {}).get("mode")
        except Exception:  # noqa: BLE001
            mode = None
        if mode == "auto":
            return None
    try:
        r = await app.approvals.ask(sid, KIND, {"subject": name, "reason": reason})
    except Exception:  # noqa: BLE001 - fail closed
        return reason
    if isinstance(r, dict) and r.get("status") == "approved":
        return None
    return f"User declined the dependency install. {reason}"
