"""AppState: wires every service together. One instance per backend process."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from .agent.builtin_tools import register_builtin
from .agent.loop import AgentRunner
from .agent.tools import ToolRegistry
from .approvals import Approvals
from .children import CHILDREN
from .config import Config, data_dir, get_config
from .db import DB
from .events import EventBus
from .features import guardrails
from .features.hookbus import HookBus
from .features.tracing import TraceRecorder
from .items import ItemIndex
from .policy import DataPolicy
from .providers.registry import ProviderRegistry
from .services import Changes, Commands, Jobs
from .tool_policy import PolicyHolder, ToolPolicy, user_policy_path
from .store import SessionStore
from .usage import UsageTracker

log = logging.getLogger(__name__)


class AppState:
    def __init__(self, config: Config | None = None, db_path: str | Path | None = None):
        self.config = config or get_config()
        self.db = DB(db_path)
        self.bus = EventBus(self.db)
        self.store = SessionStore(self.db, self.bus, self.config)
        self.usage = UsageTracker(self.db, self.bus, self.config)
        self.approvals = Approvals(self.db, self.bus, self.config)
        self.providers = ProviderRegistry(self.config)
        self.jobs = Jobs(self.db, self.bus)
        self.commands = Commands(self.jobs, self.bus)
        self.changes = Changes(self.db, self.bus)
        self.commands.extra_env = lambda sid: guardrails.env(self, sid)  # decoy secrets in agent commands
        self.items = ItemIndex(self.db, self.bus)
        self.policy = DataPolicy(self.db, self.config)
        self.tool_policy = PolicyHolder(user_policy_path())  # per-agent tool access (tool_policy.py)
        self._tool_policy_error: str | None = None
        self.turn_started: dict[str, float] = {}
        self.tools = ToolRegistry()
        register_builtin(self.tools)
        self.mcp = None  # set by the MCP manager once loaded
        self.session_tokens: dict[str, str] = {}  # approved above-high tokens for main sessions
        self.hooks = HookBus(self)  # lifecycle hooks (features/hookbus.py); none registered by default
        self.tracing = TraceRecorder(self.config.tracing, tool_names=self.tools.tools.keys(), model_names=self.config.models)
        self.runner = AgentRunner(self)
        self.extensions: dict[str, object] = {"tracing": self.tracing}
        # Short notes for the main agent's system prompt, each fn(session) -> str | None (e.g. the
        # task board's). They must depend only on the session, so the cached prompt stays the same.
        self.prompt_notes: list = []
        # The port this backend listens on (set by __main__), for local callbacks such as the MCP
        # server Claude Code sessions reach GameDevWorkstation's tools through (features/gdw_mcp.py).
        self.listen_port: int | None = None
        # The separate loopback port that serves only /mcp/gdw (set by __main__). Agents in the sandbox may connect
        # to this one, never to the API port above (red team round 3, finding 8).
        self.mcp_port: int | None = None

    def callback_port(self) -> int | None:
        """The port agents call GameDevWorkstation back on: the MCP-only port when there is one."""
        return self.mcp_port or self.listen_port

    def current_tool_policy(self) -> ToolPolicy:
        """The tool policy now in force (reloaded when the user file changes). `self.policy` is the
        data policy, so this one has its own name. A broken file is logged and published once per
        distinct error as `tool_policy.error`."""
        current = self.tool_policy.current()
        if current.broken != self._tool_policy_error:
            self._tool_policy_error = current.broken
            if current.broken:
                log.warning("tool policy is malformed, failing closed: %s", current.broken)
                self.bus.publish("tool_policy.error", {"error": current.broken})
        return current

    def worktrees_root(self, session_id: str) -> Path:
        return data_dir() / "worktrees" / session_id

    def on_startup(self) -> None:
        self.jobs.mark_orphans()
        self.approvals.expire_stale()
        for r in self.db.all("SELECT id FROM sessions WHERE status='running'"):
            self.store.repair_dangling_tool_calls(r["id"])
        self.db.execute("UPDATE sessions SET status='idle' WHERE status='running'")
        for tier, mid in self.config.tiers.items():  # older rows could hold a tier key instead of its model id
            self.db.execute("UPDATE sessions SET model=? WHERE model=?", [mid, tier])

    async def shutdown(self) -> None:
        """Quit: everything here has to finish well inside the desktop shell's 12 s before SIGKILL
        (uvicorn's graceful close takes up to 2 s of that first). Worst case about 6 s."""
        for sid in list(self.runner.running):
            await self.runner.stop(sid)
        await self.jobs.shutdown()
        # Child process groups (commands, Codex CLI, PTYs, MCP stdio servers) live in their own
        # sessions, out of reach of the shell's group kill: SIGTERM, ≤1.5 s, SIGKILL, ≤1 s.
        res = await asyncio.to_thread(CHILDREN.terminate_all)
        if res["terminated"]:
            log.info("shutdown ended child process groups: %s", res)

        async def close(ext: object) -> None:
            fn = getattr(ext, "aclose", None)
            if fn:
                try:
                    await asyncio.wait_for(fn(), 3)
                except Exception:  # noqa: BLE001 — a slow or broken extension must not block quitting
                    log.warning("shutdown: %s didn't close cleanly", type(ext).__name__, exc_info=True)

        await asyncio.gather(*(close(ext) for ext in list(self.extensions.values())))
