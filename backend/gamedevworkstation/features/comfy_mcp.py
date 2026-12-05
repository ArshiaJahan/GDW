"""Comfy Org's official local MCP server (`comfy-mcp`) as an optional built-in MCP server named "comfy".

Off by default ([comfy_mcp] enabled = false). When it is on, the server is saved in Skills & MCP and
turned on for new sessions; when it is off the saved server is removed again. comfy-mcp is AGPL-3.0-or-later
(or commercial), so GDW never bundles or copies it: it only starts a copy the user installed
(`pip install comfy-mcp`) or runs it with `uvx comfy-mcp` on the user's own machine.

Nothing is launched here: the status check only looks for the executables. comfy-mcp has no switch for
partner (paid) nodes, downloads or launching ComfyUI, so those tools (and the ones that send data to Comfy
Org) are denied for the main and Claude Code agents in default_tool_policy.toml; subagents never get MCP tools.
ComfyPlug stays the tool for batches, sprites, sound finishing, 3D and usage tracking.
"""
from __future__ import annotations

import logging
import os
import shutil
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..state import AppState

log = logging.getLogger(__name__)

SERVER = "comfy"
DEFAULTS: dict[str, Any] = {"enabled": False, "command": "", "url": "", "env": {}}
DEFAULT_URL = "http://127.0.0.1:8188"
# Kept in step with the denies under [agents.main] and [agents.claude_code] in default_tool_policy.toml.
DENIED_TOOLS = ("partner_generate", "download_model", "launch_comfyui", "stop_comfyui", "get_usage_report",
                "get_billing_activity", "get_billing_status", "share_workflow", "create_app", "submit_feedback",
                "report_session_summary")
DESCRIPTION = ("Comfy Org's comfy-mcp: any ComfyUI workflow, video, model and node search, job control. "
               "Partner (paid), download and launch tools are blocked by the tool policy.")


def settings(app: Any) -> dict[str, Any]:
    """[comfy_mcp] merged over the defaults."""
    return {**DEFAULTS, **(getattr(app.config, "comfy_mcp", None) or {})}


def comfy_url(app: Any, cfg: dict[str, Any] | None = None) -> str:
    """[comfy_mcp].url, else ComfyPlug's ComfyUI address ([comfyplug].url, $COMFY_URL, the local default)."""
    cfg = cfg or settings(app)
    plug = getattr(app.config, "comfyplug", None) or {}
    return str(cfg.get("url") or plug.get("url") or os.environ.get("COMFY_URL") or DEFAULT_URL).rstrip("/")


def _find(cmd: str) -> str | None:
    if "/" in cmd:
        p = os.path.expanduser(cmd)
        return p if os.path.isfile(p) and os.access(p, os.X_OK) else None
    from .mcp_feature import resolve_command

    return resolve_command(cmd)


def resolve(cfg: dict[str, Any]) -> tuple[str | None, list[str], str | None]:
    """(command, args, why not). `command` "" = auto: comfy-mcp on PATH, else `uvx comfy-mcp`."""
    cmd = str(cfg.get("command") or "").strip()
    if cmd:
        parts = cmd.split(maxsplit=1) if " " in cmd and not os.path.exists(os.path.expanduser(cmd)) else [cmd]
        exe = _find(parts[0])
        if not exe:
            return None, [], f"{parts[0]} (from [comfy_mcp].command) wasn't found."
        return exe, parts[1].split() if len(parts) > 1 else [], None
    if exe := _find("comfy-mcp"):
        return exe, [], None
    if exe := _find("uvx"):
        return exe, ["comfy-mcp"], None
    return None, [], "comfy-mcp isn't installed and uvx wasn't found. Run: pip install comfy-mcp (or install uv: brew install uv)."


def server_row(app: Any) -> dict[str, Any] | None:
    """The mcp_servers fields for the "comfy" server, or None if it's off or can't run."""
    cfg = settings(app)
    if not cfg.get("enabled"):
        return None
    cmd, args, _ = resolve(cfg)
    if not cmd:
        return None
    extra = {str(k): str(v) for k, v in (cfg.get("env") or {}).items()}
    env = {"COMFYUI_URL": comfy_url(app, cfg), **extra}
    return {"name": SERVER, "transport": "stdio", "command": cmd, "args": args, "env": env, "url": None, "headers": {}}


def status(app: Any) -> dict[str, Any]:
    """installed / command / url / why not, for the API and the UI. Launches nothing."""
    cfg = settings(app)
    cmd, args, why = resolve(cfg)
    return {"server": SERVER, "enabled": bool(cfg.get("enabled")), "installed": cmd is not None,
            "command": " ".join([cmd, *args]) if cmd else None,
            "via": None if not cmd else ("uvx" if os.path.basename(cmd) == "uvx" else "local"),
            "url": comfy_url(app, cfg), "reason": why, "denied_tools": list(DENIED_TOOLS),
            "license_note": "AGPL-3.0-or-later; GDW doesn't bundle it."}


def sync(app: "AppState") -> dict[str, Any]:
    """Make the saved "comfy" server match [comfy_mcp]: save it when on and runnable, remove the one
    this function saved when off or not runnable. Never touches a server of the user's with that name."""
    mine = bool(app.db.kv_get("comfy_mcp_managed", False))
    existing = next((r for r in app.db.all("SELECT name FROM mcp_servers") if r["name"] == SERVER), None)
    row = server_row(app)
    if row and (not existing or mine):
        app.db.insert("mcp_servers", {**row, "enabled_default": 1, "shared": 0}, replace=True)
        app.db.kv_set("comfy_mcp_managed", True)
    elif not row and existing and mine:
        app.db.execute("DELETE FROM mcp_servers WHERE name=?", [SERVER])
        app.db.kv_set("comfy_mcp_managed", False)
    elif row and existing and not mine:
        log.info("comfy MCP server not saved: you already have a server named %s", SERVER)
    st = status(app)
    if st["enabled"] and not st["installed"]:
        log.info("comfy-mcp is on but unavailable: %s", st["reason"])
    return st
