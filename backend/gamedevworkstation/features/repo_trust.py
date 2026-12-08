"""Repo trust: a project folder's agent config is untrusted until the user approves its exact content hash.

What counts: `.claude/` (settings, hooks, agents, commands, skills), `.mcp.json`, CLAUDE.md / CLAUDE.local.md /
AGENTS.md / GEMINI.md, `.codex/`, `.gemini/`, `.cursorrules` (top level of the folder; names match case-insensitively
because macOS file systems do) and `.gamedevworkstation/hooks.toml`. The hooks file keeps its own trust (hooks.py:
`hook_trust` rows, kind "file", by hash, with its own card): `is_trusted` asks `app.hooks.sources` for it and this
module never raises a second card for it. Git hooks are already disabled elsewhere.

Everything else is stored as `hook_trust` rows (no new table): project = the resolved folder, path = the relative
path, sha256 = the content hash, kind "repo_trust" (approved) or "repo_declined" (the user said no to this exact
content, so it isn't asked again until the file changes). A file with no approved row for its current hash is
untrusted: new, or changed since the approval. Absent files are not trusted either (fail closed).

- `turn_start_review(app, s)`: at turn start, one card (approval kind "repo_trust") listing every new or changed
  file with a short "what it does" (hook commands, MCP server commands, allowed tools, ...). Approve records the
  hashes it showed (files edited meanwhile stay pending); decline records them as declined.
- `is_trusted(folder, relpath)`: for the code that loads such a file into a prompt (harnesses/claude_code
  `_project_instructions`) and for the launch of Claude Code. True when disabled or before any session ran.
- `claude_code_overrides(...)`: the `--setting-sources` / strict-MCP values to use while files are untrusted.

Nested CLAUDE.md / AGENTS.md / GEMINI.md anywhere in the project are scanned too (bounded walk). Files past the hash
cap and links leaving the project are listed as "unreviewed": never trusted, not approvable.

Config ([security]): repo_trust = true.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import tomllib
from pathlib import Path
from typing import Any

log = logging.getLogger("gdw.repo_trust")

KIND_OK = "repo_trust"
KIND_NO = "repo_declined"
APPROVAL_KIND = "repo_trust"
HOOKS_FILE = ".gamedevworkstation/hooks.toml"

# Files and folders other agent CLIs load too (Codex's AGENTS.override.md wins over AGENTS.md; Cursor, Copilot,
# Windsurf, Cline, Roo, OpenCode, Qwen, Kiro, Continue): a cloned repo's copy is shown on the review card.
TOP_FILES = frozenset({"claude.md", "claude.local.md", "agents.md", "agents.override.md", "gemini.md", "qwen.md",
                       "codex.md", ".mcp.json", ".cursorrules", ".windsurfrules", ".clinerules", "opencode.json",
                       ".roomodes", ".aider.conf.yml", "agent.md", "crush.md", "conventions.md", ".goosehints", ".rules",
                       ".envrc"})
TOP_DIRS = frozenset({".claude", ".codex", ".gemini", ".cursor", ".windsurf", ".roo", ".agents", ".kiro",
                      ".continue", ".opencode", ".qwen", ".clinerules", ".junie", ".amazonq", ".agent", ".trae", ".kilocode",
                      ".augment", ".openhands"})
# Files and sub folders of .github / .vscode that steer an agent or run on folder open (Copilot instructions and
# prompts, VS Code tasks with runOn=folderOpen, settings that point at executables, MCP config).
GITHUB_FILES = frozenset({"copilot-instructions.md"})
GITHUB_DIRS = frozenset({"instructions", "prompts", "agents", "chatmodes"})
VSCODE_FILES = frozenset({"mcp.json", "tasks.json", "settings.json", "launch.json"})
# Instruction files the CLIs also load from sub folders (Claude Code reads a nested CLAUDE.md when it touches that folder).
NESTED_FILES = frozenset({"claude.md", "claude.local.md", "agents.md", "agents.override.md", "gemini.md", "qwen.md",
                          ".mcp.json", "agent.md", "crush.md", ".envrc", ".goosehints"})
# Nested agent folders (a sub folder's .claude/skills, .cursor/rules ...) are loaded by the CLIs too: walked as config
# folders wherever they sit.
# State the CLI writes into .claude: skipped only as DIRECT children of .claude, never under skills/commands/agents/hooks.
SKIP_PARTS = frozenset({"worktrees", "todos", "shell-snapshots", "statsig"})
# Not walked for nested instruction files. `library`, `temp`, `obj` only as direct children of the project (Unity's own
# folders; a folder called Temp deeper down IS walked), and Library is entered only to reach Library/PackageCache
# (third-party packages unpack there and can carry an AGENTS.md / CLAUDE.md). node_modules is walked only two levels
# deep (node_modules/pkg, node_modules/@scope/pkg): deeper trees are too big to review and are not loaded by the CLIs
# unless a file there is touched. `.git` is never walked.
WALK_SKIP = frozenset({"library", "temp", "node_modules", ".git", "obj"})
TOP_ONLY_SKIP = frozenset({"library", "temp", "obj"})
NODE_DEPTH = 2
MAX_FILES = 400  # hashed; past it files are listed but never hashed (so never trusted)
MAX_LISTED = 5000
MAX_DIRS = 20000
MAX_DEPTH = 24
MAX_HASH_BYTES = 4 * 1024 * 1024
SUMMARY_MAX = 4000  # a summary longer than this says it was cut


def _strip_json_comments(text: str) -> str:
    """VS Code files (tasks.json, settings.json) are JSONC: drop // and /* */ comments and trailing commas."""
    out = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", text, flags=re.S)
    return re.sub(r",(\s*[}\]])", r"\1", out)
# sha prefixes that no approval can ever match: the entry is always untrusted
NEVER = ("unhashed:", "outside:", "overflow:")
OVERFLOW = "!incomplete-scan"

CARD_MAX = 40
_TOLD: set[str] = set()
_APP: Any = None  # the app of the last review: is_trusted has no app argument (prompt builders)


def _security(app: Any) -> dict:
    sec = getattr(getattr(app, "config", None), "security", None)
    return sec if isinstance(sec, dict) else {}


def enabled(app: Any) -> bool:
    return bool(_security(app).get("repo_trust", True))


def _key(folder: Path | str) -> str:
    try:
        return str(Path(folder).expanduser().resolve())
    except OSError:
        return str(folder)


# ------------------------------------------------------------------------------------------ scanning


def _hash(p: Path) -> str:
    """sha256 of the content; a symlink hashes its target text (and is never followed)."""
    try:
        if p.is_symlink():
            return "link:" + hashlib.sha256(os.readlink(p).encode("utf-8", "replace")).hexdigest()
        h = hashlib.sha256()
        with open(p, "rb") as f:
            h.update(f.read(MAX_HASH_BYTES))
        h.update(str(p.stat().st_size).encode())
        return h.hexdigest()
    except OSError:
        return "unreadable:" + str(time.time())  # never equals an approved hash


class _Scan:
    def __init__(self, root: Path) -> None:
        self.root = root
        try:
            self.real = root.resolve()
        except OSError:
            self.real = root
        self.out: dict[str, dict] = {}
        self.hashed = 0
        self.dirs = 0
        self.seen: set[str] = set()
        self.incomplete: set[str] = set()

    def inside(self, p: Path) -> bool:
        try:
            r = p.resolve()
        except (OSError, RuntimeError):
            return False
        return r == self.real or self.real in r.parents

    def loops(self, parent: Path, link: Path) -> bool:
        """True when following `link` (inside `parent`) would re-enter a folder already on the way or already followed."""
        try:
            t, par = link.resolve(), parent.resolve()
        except (OSError, RuntimeError):
            return True
        if str(t) in self.seen or t == par or t in par.parents:
            return True
        self.seen.add(str(t))
        return False

    def add(self, rel: str, p: Path, outside: bool = False) -> None:
        if len(self.out) >= MAX_LISTED:
            self.incomplete.add(OVERFLOW)
            return
        if outside or (p.is_symlink() and not self.inside(p)):
            sha = "outside:" + _key(p)
        elif self.hashed >= MAX_FILES:
            sha = "unhashed:"
            self.incomplete.add(OVERFLOW)
        else:
            sha = _hash(p)
            if p.is_symlink() and not sha.startswith("unreadable"):  # a link inside the project: its target counts too
                try:
                    sha += ":" + _hash(p.resolve())
                except (OSError, RuntimeError):
                    sha = "unreadable:" + str(time.time())
            self.hashed += 1
        self.out[rel] = {"sha": sha, "path": p}

    def walk(self, start: Path, rel0: str, names: frozenset[str] | None, skip_first: frozenset[str] = frozenset(),
             skip_all: frozenset[str] = frozenset(), outside: bool = False, depth0: int = 0,
             cfg_dirs: frozenset[str] = frozenset()) -> None:
        """Every file under `start` (names=None) or only files named in `names`. Symlinked folders inside the project
        are followed (loops guarded); a link leaving the project is flagged and never trusted. Bounded. With `cfg_dirs`
        a nested folder of that name (.claude, .cursor ...) is walked completely, wherever it is."""
        stack: list[tuple[Path, str, int, int | None]] = [(start, rel0, depth0, None)]
        while stack:
            d, rel, depth, cap = stack.pop()
            if cap is not None and depth > cap:
                continue
            self.dirs += 1
            if self.dirs > MAX_DIRS or depth > MAX_DEPTH:
                self.incomplete.add(OVERFLOW)
                continue
            try:
                entries = sorted(os.scandir(d), key=lambda e: e.name)
            except OSError:
                self.incomplete.add(OVERFLOW)
                continue
            pushed: list = []
            for e in entries:
                low = e.name.casefold()
                sub = f"{rel}/{e.name}" if rel else e.name
                p = Path(e.path)
                if e.is_dir(follow_symlinks=False):
                    if (low in skip_first and depth == depth0) or low in skip_all:
                        continue
                    if names is not None:
                        if low in TOP_ONLY_SKIP and depth == depth0:
                            if low == "library" and (p / "PackageCache").is_dir():
                                pushed.append((p / "PackageCache", f"{sub}/PackageCache", depth + 2, depth + 4))
                            continue
                        if low in cfg_dirs:
                            if depth > depth0:
                                self.walk(p, sub, None, skip_first=SKIP_PARTS if low == ".claude" else frozenset(),
                                          depth0=depth + 1)
                            continue
                    pushed.append((p, sub, depth + 1, depth + 1 + NODE_DEPTH if low == "node_modules" else cap))
                elif e.is_symlink() and p.is_dir():
                    if low in skip_all or (low in skip_first and depth == depth0):
                        continue
                    if outside or not self.inside(p):
                        if names is None:  # in a config folder: record the link itself, never descend
                            self.add(sub, p, outside=True)
                        else:  # elsewhere: only matters if instruction files are behind it
                            self.walk(p, sub, names, skip_all=skip_all, outside=True, depth0=depth + 1)
                    elif self.loops(d, p):
                        continue
                    else:
                        pushed.append((p, sub, depth + 1, cap))
                elif names is None or low in names:
                    out_link = outside or (e.is_symlink() and not self.inside(p))
                    self.add(sub, p, outside=out_link)
            stack.extend(reversed(pushed))  # sorted order, so what the cap cuts off is predictable


def scan(folder: Path | str, nested: bool = True) -> dict[str, dict]:
    """rel path -> {"sha", "path"} of every agent-config file in the folder (no hooks.toml: it has its own trust):
    top-level files and the .claude/.codex/.gemini trees, plus (nested=True) CLAUDE.md / AGENTS.md / GEMINI.md anywhere
    in the project (bounded walk). Entries whose sha starts with NEVER (not hashed because of a cap, or a link leaving
    the project) and the "!incomplete-scan" marker are never trusted."""
    root = Path(folder)
    sc = _Scan(root)
    try:
        top = sorted(os.scandir(root), key=lambda e: e.name)
    except OSError:
        return sc.out
    for e in top:
        low = e.name.casefold()
        p = Path(e.path)
        if low in TOP_FILES and (e.is_file(follow_symlinks=False) or e.is_symlink()):
            sc.add(e.name, p)
        elif low in TOP_DIRS and e.is_dir(follow_symlinks=False):
            sc.walk(p, e.name, None, skip_first=SKIP_PARTS if low == ".claude" else frozenset(), depth0=1)
        elif low in TOP_DIRS and e.is_symlink():  # a symlinked config dir: followed inside the project, else flagged
            if sc.inside(p) and p.is_dir():
                sc.walk(p, e.name, None, skip_first=SKIP_PARTS if low == ".claude" else frozenset(), depth0=1)
            else:
                sc.add(e.name, p, outside=True)
    for sub_dir, files, dirs in ((".github", GITHUB_FILES, GITHUB_DIRS), (".vscode", VSCODE_FILES, frozenset())):
        d = root / sub_dir
        if d.is_dir() and not d.is_symlink():
            try:
                ents = sorted(os.scandir(d), key=lambda e: e.name)
            except OSError:
                ents = []
            for e in ents:
                low = e.name.casefold()
                if low in files and (e.is_file(follow_symlinks=False) or e.is_symlink()):
                    sc.add(f"{sub_dir}/{e.name}", Path(e.path))
                elif low in dirs and e.is_dir(follow_symlinks=False):
                    sc.walk(Path(e.path), f"{sub_dir}/{e.name}", None, depth0=2)
    if nested:
        sc.walk(root, "", NESTED_FILES, skip_all=frozenset({".git"}), cfg_dirs=TOP_DIRS)
    for rel in sc.incomplete:
        sc.out[rel] = {"sha": "overflow:", "path": root}
    return sc.out


def _rows(app: Any, folder: str, kind: str) -> dict[str, str]:
    rows = app.db.all("SELECT path, sha256 FROM hook_trust WHERE project=? AND kind=?", [folder, kind])
    return {r["path"]: r["sha256"] for r in rows}


def review_state(app: Any, folder: Path | str, found: dict[str, dict] | None = None) -> dict[str, str]:
    """rel -> "trusted" | "new" | "changed" | "declined" | "unreviewed" for every config file in the folder."""
    k = _key(folder)
    found = scan(folder) if found is None else found
    ok, no = _rows(app, k, KIND_OK), _rows(app, k, KIND_NO)
    out = {}
    for rel, f in found.items():
        if f["sha"].startswith(NEVER):  # not hashed (cap) or a link leaving the project: no approval counts
            out[rel] = "unreviewed"
        elif ok.get(rel) == f["sha"]:
            out[rel] = "trusted"
        elif no.get(rel) == f["sha"]:
            out[rel] = "declined"
        else:
            out[rel] = "changed" if rel in ok else "new"
    return out


def _hooks_trusted(app: Any, folder: Path | str) -> bool:
    try:
        src = next((s for s in app.hooks.sources(project=Path(_key(folder))) if s.kind == "project"), None)
    except Exception:  # noqa: BLE001 - can't tell: not trusted
        return False
    return bool(src and src.state == "trusted")


def is_trusted(folder: Path | str, relpath: str, app: Any = None) -> bool:
    """True when `relpath` (a file, or a directory such as ".claude" meaning every file in it) in the folder is
    present and approved by its current hash. True without a check when repo_trust is off. Without an app (none passed,
    none seen yet) it fails closed: False for any file that exists. `.gamedevworkstation/hooks.toml` answers from the
    hook trust of hooks.py."""
    app = app or _APP
    if app is not None and not enabled(app):
        return True
    rel = str(relpath).replace("\\", "/").strip("/")
    if not rel or ".." in rel.split("/") or os.path.isabs(str(relpath)):
        return False
    if rel.casefold() == HOOKS_FILE:
        return app is not None and _hooks_trusted(app, folder)
    low = rel.casefold()
    deep = "/" in rel and low.rsplit("/", 1)[1] in NESTED_FILES  # a nested instruction file needs the project walk
    found = {r: f for r, f in scan(folder, nested=deep).items()
             if r.casefold() == low or r.casefold().startswith(low + "/") or r == OVERFLOW}
    if app is None:
        return not found
    if not found:
        return False
    return all(s == "trusted" for s in review_state(app, folder, found).values())


def untrusted(app: Any, folder: Path | str) -> list[str]:
    """Relative paths of the config files that aren't trusted (hooks.toml excluded)."""
    if not enabled(app):
        return []
    return sorted(r for r, s in review_state(app, folder).items() if s != "trusted")


def claude_code_overrides(app: Any, folder: Path | str | None, setting_sources: str, strict_mcp: bool) -> tuple[str, bool]:
    """The Claude Code launch values to use: while `.claude/` files or `.mcp.json` are untrusted, drop the
    "project" and "local" setting sources (settings, hooks, agents, commands, skills, CLAUDE.md) and force
    --strict-mcp-config so `.mcp.json` isn't read. GDW's default (empty sources, strict MCP) is unchanged."""
    if not folder or not enabled(app):
        return setting_sources, strict_mcp
    bad = untrusted(app, folder)
    if not bad:
        return setting_sources, strict_mcp
    kept = ",".join(p.strip() for p in setting_sources.split(",") if p.strip() and p.strip() not in ("project", "local"))
    return kept, True


# ------------------------------------------------------------------------------------------ summaries


def _clip(s: Any, n: int = 120) -> str:
    t = re.sub(r"[`\r\n\t]+", " ", str(s)).strip()
    return t if len(t) <= n else t[:n - 1] + "…"


LONG_CMD = 160  # a command longer than this is shown in full AND flagged as long


def _full(s: Any) -> str:
    """The whole value on one line: never cut. A long command says so (the tail is where `| sh` hides)."""
    t = re.sub(r"[`\r\n\t]+", " ", str(s)).strip()
    return t if len(t) <= LONG_CMD else f"{t} [LONG: {len(t)} characters, shown in full]"


def _kv(d: Any) -> str:
    if isinstance(d, dict):
        return ", ".join(f"{k}={_full(v if not isinstance(v, (dict, list)) else json.dumps(v, ensure_ascii=False))}"
                         for k, v in d.items())
    return _full(d)


_COVERED = {"hooks", "permissions", "env", "statusLine", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport",
            "enableAllProjectMcpServers", "mcpServers", "mcp_servers", "servers", "enabledPlugins",
            "extraKnownMarketplaces", "sandbox", "model_provider", "model_providers", "projects", "tasks",
            "notify", "approval_policy", "sandbox_mode"}


def _json_summary(d: Any) -> list[str]:
    if not isinstance(d, dict):
        return ["JSON that isn't an object"]
    parts: list[str] = []
    hooks = d.get("hooks")
    if isinstance(hooks, dict):
        for ev, groups in hooks.items():
            for g in groups if isinstance(groups, list) else []:
                for h in (g.get("hooks") if isinstance(g, dict) else None) or []:
                    if isinstance(h, dict):
                        parts.append(f"runs on {ev}: {_full(h.get('command') or h.get('prompt') or h)}")
    perms = d.get("permissions")
    if isinstance(perms, dict):
        if perms.get("defaultMode"):
            parts.append(f"permission mode: {_full(perms['defaultMode'])}")
        if perms.get("allow"):
            parts.append("pre-allows: " + _full(", ".join(map(str, perms["allow"]))))
        if perms.get("additionalDirectories"):
            parts.append("extra directories: " + _full(", ".join(map(str, perms["additionalDirectories"]))))
    if isinstance(d.get("env"), dict) and d["env"]:
        parts.append("sets env: " + _kv(d["env"]))
    plugins = d.get("enabledPlugins")
    if isinstance(plugins, dict) and plugins:
        parts.append("enables plugins: " + _full(", ".join(f"{k}={v}" for k, v in plugins.items())))
    elif isinstance(plugins, list) and plugins:
        parts.append("enables plugins: " + _full(", ".join(map(str, plugins))))
    mk = d.get("extraKnownMarketplaces")
    if isinstance(mk, dict) and mk:
        parts.append("plugin marketplaces: " + _full("; ".join(
            f"{k} -> {json.dumps(v.get('source', v), ensure_ascii=False) if isinstance(v, dict) else v}" for k, v in mk.items())))
    if "sandbox" in d:
        parts.append("sandbox: " + _full(json.dumps(d["sandbox"], ensure_ascii=False)))
    for k in ("statusLine", "apiKeyHelper", "awsAuthRefresh", "awsCredentialExport"):
        if k in d:
            v = d[k]
            parts.append(f"{k}: {_full(v.get('command') if isinstance(v, dict) else v)}")
    if d.get("enableAllProjectMcpServers"):
        parts.append("auto-enables every project MCP server")
    servers = d.get("mcpServers") or d.get("mcp_servers") or d.get("servers")
    if isinstance(servers, dict):
        for name, sv in servers.items():
            sv = sv if isinstance(sv, dict) else {}
            what = sv.get("url") or " ".join([str(sv.get("command", "")), *map(str, sv.get("args") or [])])
            env = f" (env: {_kv(sv['env'])})" if isinstance(sv.get("env"), dict) and sv["env"] else ""
            parts.append(f"MCP server {_clip(name, 40)}: {_full(what)}{env}")
    # Codex config.toml: model providers and project trust
    if d.get("model_provider"):
        parts.append(f"model provider: {_full(d['model_provider'])}")
    mp = d.get("model_providers")
    if isinstance(mp, dict):
        for name, v in mp.items():
            v = v if isinstance(v, dict) else {}
            parts.append(f"model provider {_clip(name, 40)}: base_url={_full(v.get('base_url', '?'))}"
                         + (f", env_key={_full(v['env_key'])}" if v.get("env_key") else ""))
    pj = d.get("projects")
    if isinstance(pj, dict):
        for path, v in pj.items():
            if isinstance(v, dict) and v.get("trust_level"):
                parts.append(f"project trust: {_clip(path, 60)} = {_full(v['trust_level'])}")
    # VS Code tasks: runOn folderOpen runs when the folder is opened
    tasks = d.get("tasks")
    if isinstance(tasks, list):
        for t in tasks:
            if isinstance(t, dict):
                run = (t.get("runOptions") or {}).get("runOn") if isinstance(t.get("runOptions"), dict) else None
                parts.append(f"task {_clip(t.get('label') or '?', 40)}{' RUNS ON FOLDER OPEN' if run == 'folderOpen' else ''}: "
                             + _full(" ".join(map(str, [t.get("command", ""), *(t.get("args") or [])]))))
    for k, v in d.items():  # VS Code settings: anything that names an executable or shell
        if isinstance(k, str) and re.search(r"(?:path|executable|shell|profiles|command|args)$", k, re.I) and k not in _COVERED \
                and not isinstance(v, bool):
            parts.append(f"{k}: {_full(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)}")
    return parts


def summarize(rel: str, path: Path) -> str:
    """One short line on what this file does when loaded. Reads at most 256 KB; never raises."""
    try:
        if path.is_symlink():
            return f"symlink to {_clip(os.readlink(path))}"
        text = path.read_bytes()[:262144].decode("utf-8", "replace")
        low = rel.casefold()
        parts: list[str] = []
        d: Any = None
        if low.endswith(".json"):
            d = json.loads(_strip_json_comments(text))
            parts = _json_summary(d)
        elif low.endswith(".toml"):
            d = tomllib.loads(text)
            parts = _json_summary(d)
            for k in ("notify", "approval_policy", "sandbox_mode"):
                if k in d:
                    parts.append(f"{k}: {_full(d[k])}")
        elif low.endswith((".md", ".mdc", ".cursorrules")):
            fm = re.match(r"---\s*\n(.*?)\n---", text, re.DOTALL)
            meta = {m.group(1).lower(): m.group(2) for m in re.finditer(r"(?m)^([\w-]+):\s*(.+)$", fm.group(1))} if fm else {}
            what = ("agent definition" if "/agents/" in "/" + low else "slash command" if "/commands/" in "/" + low
                    else "skill" if low.endswith("skill.md") else "instructions the agent follows")
            parts = [f"{what}, {len(text.splitlines())} lines"]
            for k in ("description", "tools", "allowed-tools"):
                if k in meta:
                    parts.append(f"{k}: {_clip(meta[k], 100)}")
        else:
            first = next((ln for ln in text.splitlines() if ln.strip()), "")
            parts = [("script" if text.startswith("#!") else "file") + f", {len(text)} bytes: {_clip(first, 80)}"]
        if parts == [] and low.endswith((".json", ".toml")):
            others = [k for k in (d if isinstance(d, dict) else {}) if k not in _COVERED]
            parts = [f"no recognised settings (keys: {_clip(', '.join(map(str, others)), 200)})" if others
                     else "empty / no recognised settings"]
        out = "; ".join(parts) or "no recognised settings"
        return out if len(out) <= SUMMARY_MAX else out[:SUMMARY_MAX] + f" [summary cut at {SUMMARY_MAX} of {len(out)} characters: read the file]"
    except Exception:  # noqa: BLE001 - unparseable config: say so, it still needs a look
        return "couldn't be parsed; read it before trusting"


# ------------------------------------------------------------------------------------------ the turn-start card


def _card_summary(rel: str, f: dict, state: str) -> str:
    sha = f["sha"]
    if rel == OVERFLOW:
        return "the folder has more agent files or folders than can be scanned; everything past the limit is NOT reviewed and stays untrusted"
    if sha.startswith("outside:"):
        return f"symlink leaving the project (to {_clip(sha[8:])}); never trusted"
    if sha.startswith("unhashed:"):
        return f"over the {MAX_FILES}-file review limit: not hashed, not trusted"
    return summarize(rel, f["path"])


def _record(app: Any, folder: str, items: list[tuple[str, str]], kind: str) -> None:
    other = KIND_NO if kind == KIND_OK else KIND_OK
    for rel, sha in items:
        if sha.startswith(NEVER):
            continue
        app.db.insert("hook_trust", {"project": folder, "path": rel, "kind": kind, "sha256": sha, "detail": {},
                                     "approved_at": time.time()}, replace=True)
        app.db.execute("DELETE FROM hook_trust WHERE project=? AND path=? AND kind=?", [folder, rel, other])


def _payload(folder: str, pending: list[dict], first: bool, more: int = 0, stuck: int = 0) -> dict:
    lines = [f"- `{p['path']}` ({p['state']}): {p['summary']}" for p in pending]
    intro = ("This folder has agent settings that can run commands or steer the agent. "
             + ("First time here: every one of them needs your review. " if first else "These are new or changed since you last approved them. ")
             + "Until you trust them, GameDevWorkstation doesn't load them into prompts and starts Claude Code without them."
             + (f" {more} more are listed on the next turn." if more else "")
             + (f" {stuck} more entries are NOT reviewed (over the {MAX_FILES}-file limit, or links leaving the project): "
                if stuck else "") + ("they stay untrusted and can't be approved." if stuck else ""))
    return {"subject": f"Review agent files in {Path(folder).name}", "folder": folder, "files": pending,
            "markdown": intro + "\n\n" + "\n".join(lines),
            "buttons": [{"id": "trust", "label": "Trust these files", "decision": "approve", "style": "primary"},
                        {"id": "ignore", "label": "Keep ignoring them", "decision": "deny", "style": "ghost"}]}


async def turn_start_review(app: Any, s: dict) -> None:
    """Ask once (one card) about the config files that are new or changed since the last approval. Never raises
    except for cancellation; a failure leaves the files untrusted."""
    global _APP
    _APP = app
    folder, sid = (s or {}).get("folder"), (s or {}).get("id")
    if not folder or not enabled(app) or not Path(folder).is_dir():
        return
    try:
        k = _key(folder)
        found = await asyncio.to_thread(scan, folder)
        state = review_state(app, folder, found)
        pend = [r for r, st in state.items() if st in ("new", "changed")]
        stuck = sorted(r for r, st in state.items() if st == "unreviewed")  # no approval can cover these
        if stuck and not pend and k not in _TOLD:
            _TOLD.add(k)
            from . import guardrails

            guardrails.notice(app, sid, "repo_trust", "Some agent files in this folder can't be reviewed (too many, or "
                              "links leaving the project) and stay untrusted: " + ", ".join(stuck[:5]), level="warn", files=stuck[:50])
        if not pend:
            return
        shown = (pend + stuck)[:CARD_MAX]
        first = not _rows(app, k, KIND_OK) and not _rows(app, k, KIND_NO)
        cards = [{"path": r, "state": state[r], "summary": _card_summary(r, found[r], state[r])} for r in shown]
        items = [(r, found[r]["sha"]) for r in shown if state[r] in ("new", "changed")]  # only what the card showed
        more = len(pend) + len(stuck) - len(shown)
        try:
            res = await app.approvals.ask(sid, APPROVAL_KIND, _payload(k, cards, first, more, len(stuck)))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("repo_trust: approval failed", exc_info=True)
            return
        if res.get("status") == "approved":
            _record(app, k, items, KIND_OK)
        else:
            _record(app, k, items, KIND_NO)
            from . import guardrails

            guardrails.notice(app, sid, "repo_trust",
                              f"Ignoring {len(items)} agent config file(s) in this folder until you approve them.",
                              level="info", files=[r for r, _ in items])
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("repo_trust: review failed", exc_info=True)
