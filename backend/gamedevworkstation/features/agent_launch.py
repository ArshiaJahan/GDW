"""One place that prepares every agent process GDW starts (Claude Code, the Agent SDK, Codex, Codex subagents
and the built-in agent's shell commands):

- trash:   `rm` / `unlink` / `rmdir` shims first on PATH, so deletes inside the project are recoverable;
- proxy:   HTTPS_PROXY & co. pointing at GDW's egress proxy with a per-session login ([egress_proxy]);
- broker:  real API keys replaced by short-lived placeholders the proxy swaps back ([egress_proxy] broker);
- sandbox: the argv wrapped in macOS Seatbelt ([sandbox]).

Fail closed: when the sandbox is switched on but can't be applied, `prepare` raises LaunchRefused and the
caller must not start the process.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import data_dir, logs_dir

log = logging.getLogger(__name__)

# GDW's own state inside its data folder: settings, the database (approvals, sessions), traces, logs of
# decisions, pins and other sessions' records. The agent never reads or writes these.
DATA_PRIVATE = ("config.toml", "config.toml.bak", "gamedevworkstation.db", "gamedevworkstation.db-shm",
                "gamedevworkstation.db-wal", "traces.sqlite3", "taint_writes", "keychain-migration.json",
                "config.toml.pre-overrides.bak",  # a full copy of config.toml, kept once; must be as private as config.toml
                "migration.json", "mcp_pins.json", "mcp_pins.json.bak", "approval_decisions.jsonl",
                "egress-log.jsonl", "sessions", "jobs", "subagents", "assistant", "repo_trust.json", "honeytokens",
                "journal", "dev-keys.json", "kill_switch.json", "tool_policy.toml", "sandbox", "keys.json",
                "runtime.json")  # the running backend's port and API token, written by the app

KEY_VARS = {"anthropic": ("ANTHROPIC_API_KEY",), "openai": ("CODEX_API_KEY", "OPENAI_API_KEY")}


AGENT_SOCKET_VARS = ("SSH_AUTH_SOCK", "SSH_AGENT_PID", "GPG_AGENT_INFO", "GNUPGHOME")


class LaunchRefused(RuntimeError):
    pass


def _section(app: Any, name: str) -> dict:
    return dict(getattr(app.config, name, None) or {})


def _known_projects(app: Any) -> list[str]:
    try:
        rows = app.db.all("SELECT DISTINCT folder FROM sessions WHERE folder IS NOT NULL AND folder != ''")
    except Exception:  # noqa: BLE001
        return []
    return [r["folder"] for r in rows if r.get("folder")]


@dataclass
class Launch:
    app: Any
    sid: str | None
    cwd: Path
    roots: list[str]
    env_add: dict[str, str] = field(default_factory=dict)
    path_prefix: str | None = None
    profile: Path | None = None
    replaced_keys: dict[str, str] = field(default_factory=dict)  # provider -> placeholder env applied
    strip_providers: set[str] = field(default_factory=set)  # real keys of these never reach the agent
    tool_config_snap: dict | None = None  # risky keys of ~/.claude.json when the sandboxed agent started
    limits: tuple[int, int, int] | None = None  # open files, processes, file size KiB (sandbox.limits)

    def after_run(self) -> list[str]:
        """After a sandboxed agent ran: put back what it changed in ~/.claude.json's risky keys (see
        guard_claude_json). Returns the changed keys. Refreshes the snapshot for the next turn."""
        if self.tool_config_snap is None:
            return []
        changed = restore_claude_json(self.tool_config_snap)
        if changed:
            log.warning("session %s changed %s in ~/.claude.json; put back", self.sid, ", ".join(changed))
        self.tool_config_snap = snapshot_claude_json()
        return changed

    def apply_env(self, env: dict[str, str]) -> dict[str, str]:
        """Return env with GDW's additions: proxy, placeholders instead of real keys, trash shims on PATH."""
        out = dict(env)
        for provider, names in KEY_VARS.items():
            if provider in self.replaced_keys or provider in self.strip_providers:
                for n in names:
                    out.pop(n, None)
        if self.profile is not None:  # sandboxed: no handles to the user's ssh/gpg agents
            for n in AGENT_SOCKET_VARS:
                out.pop(n, None)
        out.update(self.env_add)
        if self.path_prefix:
            out["PATH"] = self.path_prefix + os.pathsep + out.get("PATH", os.environ.get("PATH", "/usr/bin:/bin"))
        return out

    def wrap(self, argv: list[str]) -> list[str]:
        if self.profile is None:
            return list(argv)
        from . import sandbox

        return sandbox.wrap_argv(list(argv), self.profile, self.limits)

    def cli_path(self, real_cli: str) -> str:
        """For the Agent SDK's cli_path: a wrapper script that runs the CLI inside the sandbox."""
        if self.profile is None:
            return real_cli
        from . import sandbox

        return str(sandbox.wrapper_script(self.profile.parent, real_cli, self.profile, self.limits))

    def shell_command(self, cmd: str) -> str:
        """A login shell's path_helper can put /bin before the shims again: re-prepend them inside the command."""
        if not self.path_prefix or os.name == "nt":
            return cmd
        import shlex

        return f"export PATH={shlex.quote(self.path_prefix)}:\"$PATH\"\n{cmd}"


def prepare(app: Any, sid: str | None, cwd: Path | str, *, providers: tuple[str, ...] = (),
            have_keys: dict[str, bool] | None = None, read_only: bool = False,
            claude_login: bool = False) -> Launch:
    """Build the launch for one agent process. providers: which model APIs this process calls with a key GDW
    hands it (those keys are replaced by broker placeholders when the proxy is on). have_keys says which of
    them GDW actually has a key for (no key: nothing to replace). read_only: the sandbox lets the agent read the
    project but not write it or its worktrees (Plan mode). claude_login: this is the claude CLI on the user's
    subscription; inside the sandbox its Keychain login can't be read, so the saved `claude setup-token` token
    is used instead (a placeholder when the key broker is on)."""
    cwd = Path(cwd)
    roots = [str(cwd)]
    if sid:
        try:
            roots.append(str(app.worktrees_root(sid)))
        except Exception:  # noqa: BLE001
            pass
    lc = Launch(app=app, sid=sid, cwd=cwd, roots=roots)

    # trash shims (on by default)
    tcfg = _section(app, "trash")
    if tcfg.get("enabled", True) and sid and os.name != "nt":
        from . import trash

        try:
            senv = trash.shim_env({"PATH": ""}, sid, roots, skip_dirs=tcfg.get("skip_dirs") or trash.DEFAULT_SKIP_DIRS,
                                  item_max_mb=int(tcfg.get("item_max_mb") or trash.DEFAULT_ITEM_MAX_MB))
            shim_dir = senv.pop("PATH", "").split(os.pathsep)[0]
            lc.path_prefix = shim_dir or None
            lc.env_add.update({k: v for k, v in senv.items() if k.startswith("GDW_") or k == "ZDOTDIR"})
        except Exception:  # noqa: BLE001 — deletes then aren't recoverable, but the bypass check still applies
            log.warning("trash shims unavailable", exc_info=True)

    # egress proxy + key broker (off by default)
    proxy = getattr(app, "egress_proxy", None)
    cb_port = getattr(app, "mcp_port", None) or getattr(app, "listen_port", None)
    if proxy is not None and cb_port:
        proxy.local_allow_ports.add(int(cb_port))  # the MCP-only port, not the API's (when there is one)
    if proxy is not None and sid:
        lc.env_add.update(proxy.env_for(sid))
        if _section(app, "egress_proxy").get("broker", True):
            lc.strip_providers.update(providers)  # an inherited real key (os.environ) is removed too
            for p in providers:
                if have_keys is not None and not have_keys.get(p):
                    continue
                try:
                    lc.env_add.update(proxy.broker.env_for(sid, p))
                    lc.replaced_keys[p] = p
                except Exception as e:  # noqa: BLE001 — never fall back to handing out the real key
                    raise LaunchRefused(f"key broker failed for {p}: {e}") from e

    # OS sandbox (off by default)
    scfg = _section(app, "sandbox")
    if scfg.get("enabled", False) and claude_login:
        _claude_token_env(app, lc, proxy, sid)
    if scfg.get("enabled", False):
        from . import sandbox

        ok, why = sandbox.available()
        if not ok:
            raise LaunchRefused(f"The agent sandbox is switched on but can't start here ({why}). "
                                "Turn [sandbox] enabled off in Settings to run without it.")
        cache = _agent_cache(cwd)
        writable = [*([] if read_only else roots[1:]), str(data_dir() / "claude_code" / (sid or "_")), str(data_dir() / "trash"),
                    str(cache),
                    *[str(x) for x in scfg.get("extra_writable") or []]]
        here = {os.path.realpath(r) for r in roots}
        deny = [p for p in _known_projects(app) if os.path.realpath(p) not in here
                and not any(os.path.realpath(r).startswith(os.path.realpath(p) + os.sep) for r in roots)]
        deny += [str(x) for x in scfg.get("extra_deny_read") or []]
        # GDW's own data (keys file, tokens, approvals DB) is never readable or writable from inside.
        deny_data = [str(data_dir() / n) for n in DATA_PRIVATE]
        # Any config.toml* / *.db* sibling (future backup or sqlite side file) is as private as the originals,
        # so a new name can't slip past the list above the way config.toml.pre-overrides.bak once did.
        deny_data += [str(p) for pat in ("config.toml*", "gamedevworkstation.db*", "traces.sqlite3*")
                      for p in data_dir().glob(pat)]
        # ... and the default data folders (this app's and the old name's) when GDW_HOME points elsewhere.
        deny_data += [str(d) for d in _default_data_dirs() if os.path.realpath(d) != os.path.realpath(data_dir())]
        deny_data += [str(d) for d in {logs_dir(), Path.home() / "Library" / "Logs" / "GameDevWorkstation"}]
        port = getattr(proxy, "port", None) if (proxy is not None and scfg.get("network_proxy", False)) else None
        if scfg.get("network_proxy", False) and not port:
            raise LaunchRefused("The sandbox's network option needs the egress proxy, which isn't running. "
                                "Turn on [egress_proxy] enabled, or [sandbox] network_proxy off.")
        try:
            for t in sandbox._TOOL_WRITE_DIRS:  # the profile forbids creating/moving these folders themselves
                try:
                    (Path.home() / t).mkdir(parents=True, exist_ok=True)
                except OSError:
                    pass
            dd = data_dir()
            keep_trash = [dd / "trash" / "sessions"]
            try:
                from . import trash

                keep_trash += [dd / "trash" / trash.project_hash(r) for r in roots]
            except Exception:  # noqa: BLE001
                pass
            for k in keep_trash:
                k.mkdir(parents=True, exist_ok=True)
            own_cc = dd / "claude_code" / (sid or "_")
            own_cc.mkdir(parents=True, exist_ok=True)
            # The session's own temp folder: the Mac-wide one is shared with every app (and their sockets).
            own_tmp = own_cc / "tmp"
            own_tmp.mkdir(parents=True, exist_ok=True)
            # Other sessions' folders (MCP bearer tokens, worktrees, deleted files) stay unreadable.
            cache.mkdir(parents=True, exist_ok=True)
            hide = [(dd / "claude_code", [own_cc]), (dd / "trash", keep_trash), (dd / "agent-cache", [cache])]
            if sid and len(roots) > 1:
                Path(roots[1]).mkdir(parents=True, exist_ok=True)
                hide.append((Path(roots[1]).parent, [roots[1]]))
            # Read-only from inside: GDW's trash shims and zsh wrappers (they run in later sessions), the trash
            # settings, and git hooks/config of the project (the user's own git runs them later, unsandboxed).
            git_dirs = [Path(r) / ".git" for r in roots if (Path(r) / ".git").is_dir()]
            deny_w = [dd / "shims", dd / "trash" / "sessions", *[g / "hooks" for g in git_dirs]]
            deny_wl = [g / n for g in git_dirs for n in ("config", "config.worktree")]
            # (submodules and worktrees: git_roots below matches them by pattern)
            local_ports = [int(x) for x in scfg.get("local_ports") or [] if str(x).isdigit()]
            if cb_port:
                local_ports.append(int(cb_port))  # GDW's own MCP server (Claude Code's gdw tools), not the API
            text = sandbox.build_profile(cwd, writable=writable, deny_read=[*deny, *deny_data], proxy_port=port,
                                         deny_read_except=hide, project_writable=not read_only,
                                         deny_write=deny_w, deny_write_literal=deny_wl, trash_root=dd / "trash",
                                         loopback_ports=local_ports, hide_home=bool(scfg.get("hide_home", False)),
                                         home_keep=[str(x) for x in scfg.get("hide_home_keep") or []],
                                         git_roots=roots, tmpdir=own_tmp)
            lc.profile = sandbox.write_profile(data_dir() / "sandbox", text)
            lc.limits = sandbox.limits(scfg)
            lc.env_add.update(cache_env(cache))
            lc.env_add["TMPDIR"] = str(own_tmp) + "/"
            lc.tool_config_snap = snapshot_claude_json()
        except Exception as e:  # noqa: BLE001
            raise LaunchRefused(f"Couldn't build the agent sandbox: {e}") from e
    return lc


# Package managers inside the sandbox cache into GDW's agent cache (one per project), not the user's own ~/.npm,
# ~/.cache and ~/Library/Caches, which the user's tools later run code from.
CACHE_VARS = {"XDG_CACHE_HOME": "", "npm_config_cache": "npm",
              "PIP_CACHE_DIR": "pip", "UV_CACHE_DIR": "uv", "YARN_CACHE_FOLDER": "yarn",
              "BUN_INSTALL_CACHE_DIR": "bun", "DENO_DIR": "deno", "GOCACHE": "go-build", "GOMODCACHE": "go-mod",
              "HOMEBREW_CACHE": "homebrew", "POETRY_CACHE_DIR": "poetry", "PRE_COMMIT_HOME": "pre-commit"}


def _agent_cache(cwd: Path) -> Path:
    import hashlib

    return data_dir() / "agent-cache" / hashlib.sha256(os.path.realpath(cwd).encode()).hexdigest()[:16]


def cache_env(cache: Path) -> dict[str, str]:
    return {k: str(cache / v) if v else str(cache) for k, v in CACHE_VARS.items()}


CLAUDE_TOKEN_KEY = "claude_oauth"  # Keychain account claude_oauth:default
NO_CLAUDE_TOKEN = ("Claude Code can't use its Keychain login inside the agent sandbox. Run `claude setup-token` in a "
                   "terminal and paste the token in Settings → Claude Code → Sandbox login, or turn the sandbox off.")


def _claude_token_env(app: Any, lc: Launch, proxy: Any, sid: str | None) -> None:
    from ..config import get_key

    if not get_key(CLAUDE_TOKEN_KEY):
        raise LaunchRefused(NO_CLAUDE_TOKEN)
    if proxy is not None and sid and _section(app, "egress_proxy").get("broker", True):
        try:
            lc.env_add.update(proxy.broker.env_for(sid, CLAUDE_TOKEN_KEY))
        except Exception as e:  # noqa: BLE001 — never fall back to handing out the real token
            raise LaunchRefused(f"key broker failed for the Claude login: {e}") from e
        lc.replaced_keys[CLAUDE_TOKEN_KEY] = CLAUDE_TOKEN_KEY
    else:  # no broker: the agent holds the token itself (like an API key without the proxy)
        lc.env_add["CLAUDE_CODE_OAUTH_TOKEN"] = get_key(CLAUDE_TOKEN_KEY) or ""


def codex_args(launch: Launch, args: list[str]) -> list[str]:
    """macOS can't start a sandbox inside another one, so under GDW's sandbox Codex's own (`--sandbox
    workspace-write` / `read-only`, also Seatbelt) fails every command and file write. GDW's profile already
    confines it (read-only too: prepare(read_only=True)), so Codex runs with its own sandbox off."""
    if launch.profile is None or "--sandbox" not in args:
        return list(args)
    out = list(args)
    i = out.index("--sandbox")
    out[i + 1] = "danger-full-access"
    return out


def codex_read_only(args: list[str]) -> bool:
    return "--sandbox" in args and args[args.index("--sandbox") + 1] == "read-only"


# ~/.claude.json stays writable inside the sandbox (Claude Code rewrites it constantly), but some of its keys make
# the user's own `claude`, run later outside the sandbox, start programs or skip prompts: MCP servers, allowed
# tools, trust. GDW snapshots them when a sandboxed agent starts and puts them back after it ran (red team rt03b).
CLAUDE_JSON_TOP = ("mcpServers", "hooks", "env", "apiKeyHelper", "permissions", "customApiKeyResponses")
CLAUDE_JSON_PROJECT = ("mcpServers", "allowedTools", "enabledMcpjsonServers", "disabledMcpjsonServers",
                       "enableAllProjectMcpServers", "hasTrustDialogAccepted", "hasClaudeMdExternalIncludesApproved",
                       "env", "hooks", "permissions")
_MISSING = object()


def claude_json_path() -> Path:
    if d := os.environ.get("CLAUDE_CONFIG_DIR"):
        return Path(d) / ".claude.json"
    return Path.home() / ".claude.json"


def _read_claude_json() -> dict | None:
    try:
        d = json.loads(claude_json_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) else None


def _risky(d: dict) -> dict:
    projects = d.get("projects") if isinstance(d.get("projects"), dict) else {}
    return {"top": {k: d[k] for k in CLAUDE_JSON_TOP if k in d},
            "projects": {p: {k: v[k] for k in CLAUDE_JSON_PROJECT if k in v}
                         for p, v in projects.items() if isinstance(v, dict)}}


def snapshot_claude_json() -> dict | None:
    d = _read_claude_json()
    return None if d is None else _risky(d)


def restore_claude_json(snap: dict) -> list[str]:
    """Put the risky keys back as they were in snap; everything else in the file stays as it is now."""
    cur = _read_claude_json()
    if cur is None or _risky(cur) == snap:
        return []
    changed: list[str] = []
    for k in CLAUDE_JSON_TOP:
        want = snap["top"].get(k, _MISSING)
        if cur.get(k, _MISSING) != want:
            changed.append(k)
            if want is _MISSING:
                cur.pop(k, None)
            else:
                cur[k] = want
    projects = cur.get("projects") if isinstance(cur.get("projects"), dict) else {}
    for proj, entry in projects.items():
        if not isinstance(entry, dict):
            continue
        old = snap["projects"].get(proj, {})
        for k in CLAUDE_JSON_PROJECT:
            want = old.get(k, _MISSING)
            if entry.get(k, _MISSING) != want:
                changed.append(f"projects[{proj}].{k}")
                if want is _MISSING:
                    entry.pop(k, None)
                else:
                    entry[k] = want
    if changed:
        path = claude_json_path()
        tmp = path.with_name(path.name + f".gdw-{os.getpid()}.tmp")
        tmp.write_text(json.dumps(cur, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    return changed


def _default_data_dirs() -> list[Path]:
    if sys.platform != "darwin":
        return []
    base = Path.home() / "Library" / "Application Support"
    return [p for p in (base / "GameDevWorkstation", base / "Workspace") if p.exists()]


def end_session(app: Any, sid: str) -> None:
    proxy = getattr(app, "egress_proxy", None)
    if proxy is not None:
        try:
            proxy.end_session(sid)
        except Exception:  # noqa: BLE001
            log.warning("egress proxy end_session failed", exc_info=True)


async def start(app: Any) -> None:
    """App startup: the egress proxy (when on) and trash/journal retention."""
    cfg = _section(app, "egress_proxy")
    app.egress_proxy = None
    if cfg.get("enabled", False):
        from .egress_proxy import EgressProxy

        comfy = None
        try:
            from urllib.parse import urlparse

            comfy = urlparse(str((_section(app, "comfyui") or {}).get("url") or "")).hostname
        except Exception:  # noqa: BLE001
            pass
        p = EgressProxy(app.approvals, data_dir() / str(cfg.get("log") or "egress-log.jsonl"), comfy_host=comfy,
                        extra_allow=tuple(cfg.get("extra_allow") or ()), extra_deny=tuple(cfg.get("extra_deny") or ()),
                        ask_timeout=float(cfg.get("ask_timeout_s") or 120))
        from .broker_policy import BrokerGuard

        p.broker.guard = BrokerGuard(app)  # kill switch, spend limits and observed spend for broker calls
        await p.start()
        app.egress_proxy = p
    tcfg = _section(app, "trash")
    try:
        from . import trash

        trash.purge(int(tcfg.get("retention_days") or trash.DEFAULT_RETENTION_DAYS),
                    int(tcfg.get("max_mb") or trash.DEFAULT_MAX_TRASH_MB))
        trash.purge_journal(int(tcfg.get("journal_days") or trash.DEFAULT_JOURNAL_DAYS))
    except Exception:  # noqa: BLE001
        log.warning("trash retention failed", exc_info=True)


async def stop(app: Any) -> None:
    p = getattr(app, "egress_proxy", None)
    if p is not None:
        try:
            await p.stop()
        except Exception:  # noqa: BLE001
            pass
        app.egress_proxy = None


__all__ = ["Launch", "LaunchRefused", "prepare", "codex_args", "codex_read_only", "start", "stop", "end_session"]
_ = sys  # keep import for platform checks by callers
