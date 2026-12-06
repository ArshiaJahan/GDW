"""Subagent permission ceiling: a subagent never has more power than the agent that spawned it.

Pure checks, used by features/subagents.py (and, for Claude Code's own Task/Agent subagents, by the
PreToolUse hook through `cc_subagent_refusal`). Every check fails closed: when it can't decide it refuses.

Rules
1. effective tools = requested ∩ the subagent tool policy ∩ what the parent has (the main agent's policy, or the
   parent subagent's own grant, all the way up) ∩ what Plan only mode allows. Tier, effort, turns and the spend cap
   of a nested unit can't exceed its parent's. A child never asks for a wider permission mode than the session's.
2. Subagents never get tools that approve or resolve a card, change the permission mode, edit policy / config /
   allowlists, add MCP servers or approve effort (FORBIDDEN_TOOLS + patterns).
3. Text moving between agents is wrapped as untrusted data (`untrusted_text`).
4. A Codex CLI unit's sandbox is never wider than the parent's grant allows (`codex_sandbox`).
"""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterable

from ..agent.tools import wrap_untrusted
from ..core.types import EFFORT_LEVELS

if TYPE_CHECKING:
    from ..agent.tools import ToolContext
    from .subagents import Subagent, SubagentManager

WRITE_TOOLS = {"write_file", "edit_file", "delete_file", "run_command"}
SANDBOXES = ("read-only", "workspace-write")  # never danger-full-access

MODE_RANK = {"plan": 0, "ask": 1, "accept_edits": 2, "auto": 3}
TIER_RANK = {"claude.fast": 1, "claude.standard": 2, "claude.deep": 3, "codex.fast": 1, "codex.standard": 2,
             "codex.deep": 3, "codex.computer": 2, "codex.cli": 2}

# Tools a subagent can never hold, by name: they control other agents, approvals, effort, mode, policy, config or MCP.
FORBIDDEN_TOOLS = frozenset({
    "spawn_subagent", "get_subagent_result", "message_subagent", "stop_subagent", "request_effort_approval",
    "merge_worktree", "discard_worktree", "record_unit_outcome", "get_delegation_stats",
    "approve", "mcp__gdw__approve", "add_mcp_server", "test_mcp_server", "create_skill", "install_skill_from_url",
    "run_gate", "campaign_submit_plan", "campaign_phase_done", "chain_step_done", "campaign_pause",
})
FORBIDDEN_PATTERNS = ("*approv*", "*permission*", "*allowlist*", "*policy*", "*set_mode*", "*_mode", "*mcp_server*",
                      "*effort_approval*", "*update_config*", "*set_config*", "*set_setting*")


class SpawnRefused(ValueError):
    """The spawn asks for more than its parent has."""


def is_forbidden_tool(name: str) -> bool:
    n = name.lower()
    return name in FORBIDDEN_TOOLS or any(fnmatch.fnmatchcase(n, p) for p in FORBIDDEN_PATTERNS)


# ------------------------------------------------------------------ the parent


@dataclass(frozen=True)
class Parent:
    """What the spawning agent has. `tools` None = the main agent (decided by the main tool policy)."""
    id: str
    mode: str
    tools: frozenset[str] | None = None
    tier: str | None = None
    effort: str | None = None
    run_cap: float | None = None
    max_turns: int | None = None

    @property
    def is_main(self) -> bool:
        return self.tools is None


def _from_sub(s: "Subagent", mode: str) -> Parent:
    return Parent(id=s.id, mode=mode, tools=frozenset(s.tools), tier=s.tier, effort=s.effort, run_cap=s.run_cap,
                  max_turns=s.max_turns)


def resolve_parent(mgr: "SubagentManager", ctx: "ToolContext") -> Parent:
    """The spawning agent: the main agent, or (nested) the running subagent whose run id this context carries.
    Any other role (hook, assistant, a forged run id) can't spawn."""
    mode = ctx.mode if ctx.mode in MODE_RANK else "plan"  # an unknown mode is treated as the narrowest
    if ctx.role == "main":
        return Parent(id=ctx.run_id, mode=mode)
    if ctx.role == "subagent":
        s = mgr.subs.get(ctx.run_id)
        if s is not None and s.session_id == ctx.session_id:
            return _from_sub(s, mode)
    raise SpawnRefused(f"Only the main agent (or a subagent of this session) can spawn units, not role '{ctx.role}'.")


def parent_of(mgr: "SubagentManager", sub: "Subagent", mode: str) -> Parent:
    """The parent of an existing unit, looked up live (so a parent that lost a tool takes it from its children)."""
    if not sub.parent_id:
        return Parent(id="main", mode=mode)
    p = mgr.subs.get(sub.parent_id)
    if p is None:
        return Parent(id=sub.parent_id, mode=mode, tools=frozenset(), tier="", effort="none", run_cap=None)  # fail closed
    return _from_sub(p, mode)


def parent_has_tool(app: Any, parent: Parent, session: dict | None, name: str) -> bool:
    if is_forbidden_tool(name):
        return False
    if parent.tools is not None:
        return name in parent.tools
    t = app.tools.tools.get(name)
    if t is not None and t.subagent_only:
        # Tools made only for units (screenshot_plan ...): the main agent never calls them itself but may hand
        # them out; a unit parent (parent.tools above) can only pass on what it holds.
        if not parent.is_main:
            return False
        try:
            return t.offered(session) and app.current_tool_policy().decide("subagent", name).allowed
        except Exception:  # noqa: BLE001 — can't tell: refuse
            return False
    if t is None:
        owns = getattr(getattr(app, "mcp", None), "owns", None)
        registered = bool(owns and owns(name))
    else:
        registered = t.offered(session)
    try:
        return registered and app.current_tool_policy().decide("main", name).allowed
    except Exception:  # noqa: BLE001 — can't tell: refuse
        return False


def mode_allows_tool(mode: str, name: str) -> bool:
    """Plan only mode: no edits, deletes or commands for anyone, children included."""
    return not (mode == "plan" and name in WRITE_TOOLS) and mode in MODE_RANK


def intersect_tools(app: Any, parent: Parent, session: dict | None, names: Iterable[str]) -> tuple[list[str], list[str]]:
    """(granted, removed): `names` kept only if the parent has the tool and the mode allows it."""
    granted, removed = [], []
    for n in names:
        (granted if parent_has_tool(app, parent, session, n) and mode_allows_tool(parent.mode, n) else removed).append(n)
    return granted, removed


def live_refusal(app: Any, mgr: "SubagentManager", sub: "Subagent", session: dict | None, name: str) -> str | None:
    """Re-checked on every tool call of a unit: a tool the parent lost (or Plan only mode) stops working at once."""
    mode = (session or {}).get("mode", "plan")
    parent = parent_of(mgr, sub, mode if mode in MODE_RANK else "plan")
    if not parent_has_tool(app, parent, session, name):
        return f"Tool '{name}' is not available: the agent that started this unit doesn't have it."
    if not mode_allows_tool(parent.mode, name):
        return f"Session is in Plan only mode: '{name}' is not available to subagents."
    return None


# ------------------------------------------------------------------ ceilings


def check_ceiling(parent: Parent, *, tier: str, effort: str, requested_mode: str | None, run_cap: float | None,
                  max_turns: int) -> tuple[float | None, int]:
    """Refuse a mode, tier or effort above the parent's; clamp the spend cap and turns to the parent's.
    Returns (run_cap, max_turns) after clamping. The main agent has no tier/effort ceiling here (the user's
    effort approval, caps and routing apply)."""
    if requested_mode is not None:
        if requested_mode not in MODE_RANK:
            raise SpawnRefused(f"Unknown permission mode '{requested_mode}'.")
        if MODE_RANK[requested_mode] > MODE_RANK.get(parent.mode, 0):
            raise SpawnRefused(f"A unit can't run in '{requested_mode}' mode: its parent is in '{parent.mode}' mode.")
    if effort not in EFFORT_LEVELS:
        raise SpawnRefused(f"Unknown effort '{effort}'.")
    if parent.is_main:
        return run_cap, max_turns
    if parent.effort not in EFFORT_LEVELS or EFFORT_LEVELS.index(effort) > EFFORT_LEVELS.index(parent.effort):
        raise SpawnRefused(f"Effort '{effort}' is above the parent unit's '{parent.effort}'.")
    if tier_above(tier, parent.tier):
        raise SpawnRefused(f"Tier {tier} is above the parent unit's tier {parent.tier}.")
    if parent.run_cap:
        run_cap = min(run_cap, parent.run_cap) if run_cap else parent.run_cap
    if parent.max_turns:
        max_turns = min(max_turns, parent.max_turns)
    return run_cap, max_turns


def tier_above(tier: str, cap: str | None) -> bool:
    """True when `tier` ranks above `cap` (unknown tiers count as above: fail closed)."""
    return TIER_RANK.get(tier or "", 99) > TIER_RANK.get(cap or "", 0)


def escalation_allowed(mgr: "SubagentManager", sub: "Subagent", tier: str) -> bool:
    """An auto unit may move to a stronger tier only up to its parent's tier (a main-spawned unit has no ceiling)."""
    if not sub.parent_id:
        return True
    p = mgr.subs.get(sub.parent_id)
    return p is not None and not tier_above(tier, p.tier)


def codex_sandbox(app: Any, parent: Parent, session: dict | None, child_tools: Iterable[str]) -> str:
    """The Codex CLI sandbox: workspace-write only when Plan isn't on, the child's grant has every write tool AND the
    parent has them all; anything else (including any doubt) is read-only."""
    try:
        if (session or {}).get("mode", "plan") == "plan" or parent.mode == "plan":
            return "read-only"
        child = set(child_tools)
        if WRITE_TOOLS <= child and all(parent_has_tool(app, parent, session, t) for t in WRITE_TOOLS):
            return "workspace-write"
    except Exception:  # noqa: BLE001
        pass
    return "read-only"


# ------------------------------------------------------------------ messages


def untrusted_text(text: str, source: str) -> str:
    """Text one agent produced, as the other agent (or the user's model) sees it: a fresh-nonce untrusted block, with
    any untrusted tag inside it defanged (so a child result can't close its own block)."""
    return wrap_untrusted(text, source)


# ------------------------------------------------------------------ Claude Code's own subagents

# Permission modes of the Claude Code Task/Agent tool (`mode` input) and the GDW mode each is no wider than.
_CC_MODE_RANK = {"plan": 0, "dontask": 0, "default": 1, "manual": 1, "ask": 1, "acceptedits": 2, "auto": 3}
_CC_SESSION_RANK = {"plan": 0, "ask": 1, "accept_edits": 2, "auto": 3}
CC_SUBAGENT_FORBIDDEN = frozenset({"ExitPlanMode", "EnterPlanMode", "mcp__gdw__approve"})


def cc_subagent_refusal(name: str, inp: dict | None, *, session_mode: str, from_subagent: bool,
                        cwd: str | None = None, policy: Any = None) -> str | None:
    """For the PreToolUse hook. Refuses (1) a Task/Agent spawn that asks for a permission mode above the session's,
    unknown, or bypassing, and (2) mode/approval tools called from inside a Claude Code subagent
    (hook input carries `agent_id` for those). None = no objection."""
    inp = inp if isinstance(inp, dict) else {}
    if from_subagent and (name in CC_SUBAGENT_FORBIDDEN or is_forbidden_tool(name)):
        return f"{name} is not available to a subagent: only the main agent may change the mode or approve."
    if name in ("Task", "Agent"):
        cap = _CC_SESSION_RANK.get(session_mode)
        wants = [v for k, v in inp.items()
                 if isinstance(k, str) and re.sub(r"[\s_-]", "", k).lower() in ("mode", "permissionmode")]
        ranks = set()
        for want in wants:
            key = re.sub(r"[\s_-]", "", str(want)).lower() if want is not None else ""
            if want is None or cap is None or key not in _CC_MODE_RANK or _CC_MODE_RANK[key] > cap:
                return (f"A subagent can't run in '{want}' permission mode while the session is in "
                        f"'{session_mode}' mode.")
            ranks.add(_CC_MODE_RANK[key])
        if len(ranks) > 1:
            return "A subagent spawn names conflicting permission modes: refused."
        sub_type = inp.get("subagent_type", inp.get("subagentType"))
        if sub_type is not None:
            return _definition_refusal(sub_type, session_mode=session_mode, cwd=cwd, policy=policy)
    return None


_FRONTMATTER = re.compile(r"\A\ufeff?---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|\Z)", re.S)


def _parse_frontmatter(text: str) -> dict[str, str]:
    m = _FRONTMATTER.match(text)
    if not m:
        raise ValueError("no frontmatter")
    out: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if not line.strip() or line.lstrip().startswith("#") or line[:1] in " \t-":
            continue
        k, sep, v = line.partition(":")
        if not sep:
            raise ValueError("bad frontmatter line")
        out[re.sub(r"[\s_-]", "", k).lower()] = v.strip().strip("\"'")
    return out


def _definition_refusal(sub_type: Any, *, session_mode: str, cwd: str | None, policy: Any) -> str | None:
    """A subagent_type named by a Task/Agent call may have a definition (project or user .claude/agents/<name>.md) that
    sets permissionMode or tools. Refused when its mode is wider than the session's, unknown, or its tools aren't all
    allowed by the policy; an unreadable or unparseable definition is refused (fail closed)."""
    from pathlib import Path

    if not isinstance(sub_type, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", sub_type):
        return f"Subagent type {sub_type!r} isn't a plain name: refused."
    name = sub_type.split(":")[-1]
    dirs = [Path.home() / ".claude" / "agents"]
    if cwd:
        dirs.insert(0, Path(cwd) / ".claude" / "agents")
    for d in dirs:
        f = d / f"{name}.md"
        try:
            if not f.is_file():
                continue
            fm = _parse_frontmatter(f.read_text(encoding="utf-8", errors="strict"))
        except Exception:  # noqa: BLE001
            return f"Subagent definition {f} can't be read or parsed: refused."
        mode = fm.get("permissionmode")
        if mode is not None:
            key = re.sub(r"[\s_-]", "", mode).lower()
            cap = _CC_SESSION_RANK.get(session_mode)
            if cap is None or key not in _CC_MODE_RANK or _CC_MODE_RANK[key] > cap:
                return (f"Subagent '{sub_type}' is defined with permissionMode '{mode}', wider than the session's "
                        f"'{session_mode}' mode ({f}).")
        tools = fm.get("tools")
        if tools is not None:
            if policy is None:
                return f"Subagent '{sub_type}' defines tools but no tool policy is available to check them: refused."
            for t in (x.strip() for x in tools.strip("[]").split(",")):
                if not t:
                    continue
                try:
                    ok = policy.decide("claude_code", t).allowed and not policy.builtin_denied(t)
                except Exception:  # noqa: BLE001
                    ok = False
                if not ok:
                    return f"Subagent '{sub_type}' is defined with tool '{t}', which the session's tool policy lacks ({f})."
        return None
    return None
