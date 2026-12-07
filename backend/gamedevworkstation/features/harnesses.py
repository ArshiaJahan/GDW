"""Alternative harnesses for the main agent of a session.

- builtin: GameDevWorkstation's own loop (agent/loop.py) — supports subagents, delegation, ElevenLabs, MCP.
- agent_sdk: the Claude Agent SDK (Claude Code's loop and tools) in the session folder.
- codex_cli: `codex exec` in the session folder, resumed across turns.
- claude_code: the user's own `claude` CLI, logged in with their subscription, one long-lived
  stream-json process per session (features/claude_code.py).

Both keep the transcript in GameDevWorkstation's own format (tool calls paired with results), so a
session can switch harness while idle.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable

from fastapi import APIRouter, FastAPI

from ..procs import NEW_GROUP
from ..agent.tools import GIT_WRITE_REFUSED, in_git_metadata
from .. import egress
from . import guardrails, taint
from ..config import get_key, sessions_dir
from ..core.effort import check_effort
from ..core.types import (Message, TextBlock, ThinkingBlock, ToolResultBlock, ToolUseBlock, Usage,
                          new_id)
from ..providers.base import compute_cost
from ..providers.registry import chat_result

if TYPE_CHECKING:
    from ..app import AppState
    from .tracing import Span

READ_ONLY_SDK_TOOLS = {"Read", "Glob", "Grep", "LS", "WebSearch", "TodoWrite", "NotebookRead", "Task", "Agent"}
# WebFetch is read-only too, but gate() first checks its URL: http(s) to a public host only, never this
# Mac or its network (the same rule as web_fetch; the CLI connects itself, so this is a pre-check).
WEB_FETCH_SDK_TOOLS = {"WebFetch"}
EDIT_SDK_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
# Tools with no side effects of their own that the PreToolUse hook leaves to the CLI's rules and
# can_use_tool (plan-mode exits, questions, reading or stopping a background shell, loading a skill).
DEFERRED_SDK_TOOLS = {"BashOutput", "KillShell", "KillBash", "TaskOutput", "TaskStop", "ExitPlanMode",
                      "EnterPlanMode", "AskUserQuestion", "ToolSearch", "Skill"}
# The hook waits for the user's answer on an approval card; past this it fails, which blocks the call.
HOOK_TIMEOUT_S = 24 * 3600
PROJECT_INSTRUCTIONS = ("CLAUDE.md", ".claude/CLAUDE.md")
PROJECT_INSTRUCTIONS_MAX_CHARS = 40_000
SDK_MODE = {"ask": "default", "accept_edits": "acceptEdits", "plan": "plan", "auto": "auto"}
log = logging.getLogger(__name__)
DEFER = "defer"


def tool_advice(app: Any, session: dict, sid: str, name: str, inp: dict) -> tuple[str | None, str | None]:
    """(deny reason, extra context) from features/tool_hints for a call GDW's gate didn't refuse: the Unity
    steering deny (raw `Unity -batchmode` -> the unity.sh command) or a skill hint / --timeout nudge."""
    try:
        from . import tool_hints

        adv = tool_hints.pre_tool_advice(app, {**(session or {}), "id": sid}, name, inp if isinstance(inp, dict) else {})
    except Exception:  # noqa: BLE001 — advice never breaks a tool call
        log.exception("tool_hints failed")
        return None, None
    if adv.get("decision") == "deny":
        return str(adv.get("reason") or "Use the project's unity.sh instead."), None
    return None, (adv.get("additional_context") or adv.get("reason") or None)
# Recap of earlier turns for a provider thread that starts without them (bounded).
RECAP_MESSAGES = 12
RECAP_MESSAGE_CHARS = 400
RECAP_SUMMARY_CHARS = 2000
RECAP_MAX_CHARS = 6000


def start_harness_span(app: AppState, harness: str, sid: str, run_id: str, model: str,
                       effort: str | None, *, role: str = "main", job_id: str | None = None) -> Span:
    return app.tracing.start(
        "invoke_agent", category="harness", session_id=sid, run_id=run_id,
        attrs={"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": role, "gdw.role": role,
               "gdw.harness": harness, "gdw.visibility": "harness", "gen_ai.request.model": model,
               **({"gdw.effort": effort} if effort is not None else {}),
               **({"gdw.job.id": job_id} if job_id is not None else {})},
    )


def _cwd(session: dict) -> Path:
    if session.get("folder"):
        return Path(session["folder"])
    d = sessions_dir() / session["id"]
    d.mkdir(parents=True, exist_ok=True)
    return d


def _project_instructions(cwd: Path) -> str | None:
    """The folder's CLAUDE.md files as a system prompt (the Agent SDK harness loads no settings files,
    so the CLI doesn't read them itself). Bounded; None when there are none."""
    parts = []
    root = cwd.resolve()
    for rel in PROJECT_INSTRUCTIONS:
        f = cwd / rel
        try:
            from . import repo_trust

            if not repo_trust.is_trusted(cwd, rel):  # an unapproved CLAUDE.md never reaches the prompt
                continue
        except Exception:  # noqa: BLE001 - fail closed
            continue
        try:
            if f.is_file() and root in f.resolve().parents:  # not a symlink out of the folder
                parts.append(f"Contents of {f} (project instructions):\n\n{f.read_text(errors='replace', encoding="utf-8")}")
        except OSError:
            continue
    return "\n\n".join(parts)[:PROJECT_INSTRUCTIONS_MAX_CHARS] or None


async def _web_fetch_refusal(url: str) -> str | None:
    """None when the SDK's WebFetch may fetch `url`, else why not: only http(s) URLs whose host
    resolves to public addresses only (no localhost, private, link-local, CGNAT/Tailscale ranges)."""
    import httpx

    from ..safe_fetch import DEFAULT_PORT, UnsafeURL, resolve_public

    try:
        u = httpx.URL(url.strip())
    except (httpx.InvalidURL, TypeError):
        return "Not a valid URL."
    if u.scheme not in ("http", "https") or not u.host:
        return "WebFetch: only http or https URLs."
    try:
        await resolve_public(u.host, u.port or DEFAULT_PORT[u.scheme])
    except UnsafeURL as e:
        return f"WebFetch refused: {e} Only public web pages can be fetched."
    except Exception as e:  # noqa: BLE001 — can't check it, so it isn't fetched
        return f"WebFetch refused: couldn't check {u.host} ({type(e).__name__})."
    return None


def _prompt_text(msg: Message) -> str:
    parts = []
    for b in msg.content:
        if isinstance(b, TextBlock):
            parts.append(b.text)
        elif getattr(b, "path", None):
            parts.append(f"[Attached {b.type}: {b.path}]")
    return "\n\n".join(parts)


async def ask_tool(app: "AppState", sid: str, cwd: Path, name: str, inp: dict,
                   reason: str | None = None) -> str | None:
    """Show the approval card for a tool, returning a refusal reason if declined."""
    if name in EDIT_SDK_TOOLS:
        target = inp.get("file_path") or inp.get("path") or inp.get("notebook_path")
        res = await app.approvals.ask(sid, "edit", {
            "subject": target or name, "path": target, "action": name.lower(),
            "old": str(inp.get("old_string", ""))[:500],
            "new": str(inp.get("new_string", inp.get("content", "")))[:500]})
    else:
        cmd = inp.get("command", "") if name == "Bash" else f"{name} {json.dumps(inp)[:300]}"
        res = await app.approvals.ask(sid, "command", {
            "subject": cmd if name == "Bash" else name, "command": cmd, "cwd": str(cwd),
            **({"reason": f"Auto mode always asks for this: {reason}"} if reason else {})})
    return None if res["status"] == "approved" else "The user declined."


def make_gate(app: "AppState", session: Callable[[], dict], cwd: Path,
              proposed_edits: dict[str, Path]) -> Callable[[str, dict, str | None], Awaitable[str | None]]:
    """GameDevWorkstation's decision for one Claude Code tool call (Agent SDK and claude_code harnesses):
    the returned gate(name, input, tool_use_id) is None to allow, DEFER to leave the decision to Claude Code,
    or a reason for refusal.
    Folder scope, data policy, Plan mode, git metadata, the before-write snapshot and the approval
    cards all live here. `session()` gives the session as it is now (its mode can change mid-turn);
    proposed edit paths are keyed by tool use ID for confirmation from the tool result."""
    sid = session()["id"]
    roots = [cwd.resolve(), app.worktrees_root(sid).resolve()]

    def full_path(path_str: str) -> Path:
        p = Path(path_str).expanduser()
        return (p if p.is_absolute() else cwd / p).resolve()

    def inside(path_str: str | None) -> bool:
        if not path_str:
            return True  # tools default to the working folder
        full = full_path(path_str)
        return any(full == r or r in full.parents for r in roots)

    def policy_refusal(name: str) -> str | None:
        """The policy part of the gate: malformed-policy fallback and builtin_deny. Applies to every tool."""
        tool_policy = app.current_tool_policy() if hasattr(app, "current_tool_policy") else None
        if tool_policy is None:
            return None
        if why := tool_policy.cc_broken_refusal(name):
            return why  # malformed policy: fail closed, allowlists don't override
        if tool_policy.builtin_denied(name):
            return f"{name} is not allowed for Claude Code sessions by the tool policy."
        return None

    async def _gate(name: str, inp: dict, tool_use_id: str | None) -> str | None:
        s = session()
        auto = s["mode"] == "auto"
        allowed = DEFER if auto else None
        target = inp.get("file_path") or inp.get("path") or inp.get("notebook_path")
        tool_policy = app.current_tool_policy() if hasattr(app, "current_tool_policy") else None
        if why := policy_refusal(name):
            return why
        # Untrusted content seen this turn: exit actions (network, push, install, writes outside the project, another
        # MCP server) ask in every mode, before the Auto classifier, the fast path and the allowlists below.
        if why := await taint.check_and_confirm(app, sid, name, inp, cwd=cwd):
            return why
        if name in READ_ONLY_SDK_TOOLS | EDIT_SDK_TOOLS and not inside(target):
            return f"{target} is outside the session folder."
        if name in READ_ONLY_SDK_TOOLS:
            if target and not app.policy.allows_path(full_path(target), "anthropic"):
                return "That file is marked sensitive."
            if name == "WebSearch" and tool_policy is not None and tool_policy.egress_scan_web_fetch():
                for text in (str(inp.get("query") or ""), str(inp.get("url") or "")):
                    if refusal := egress.check_url(app, sid, text, tool_policy.egress_extra_patterns()):
                        return refusal
                if refusal := egress.check_args(app, sid, inp, tool_policy.egress_extra_patterns()):
                    return refusal
            if name in ("Grep", "Glob") and (target or name == "Glob"):  # secret files reached by a search
                root = full_path(target) if target else cwd
                found = await asyncio.to_thread(egress.search_targets, root, [inp.get("glob"), inp.get("pattern") if name == "Glob" else None])
                for secret in found:
                    await asyncio.to_thread(egress.taint_secret_path, app, sid, secret)
            named = next((x for x in (target, full_path(target)) if egress.is_secret_file(x)), None) if target else None
            if name == "Read" and named is not None:  # the requested name or the symlink target's
                try:  # remember the secret values so a later tool call that carries them is refused
                    with full_path(target).open(encoding="utf-8", errors="replace") as fh:
                        egress.taint_file(app, sid, named, fh.read(200000))
                except Exception:  # noqa: BLE001
                    pass
            return allowed
        if name in WEB_FETCH_SDK_TOOLS:
            url = str(inp.get("url") or "")
            if refusal := await _web_fetch_refusal(url):
                return refusal
            if tool_policy is not None and tool_policy.egress_scan_web_fetch():
                if refusal := egress.check_url(app, sid, url, tool_policy.egress_extra_patterns()):
                    return refusal
            return allowed
        if name in EDIT_SDK_TOOLS:
            if s["mode"] == "plan":
                return "Plan only mode: no edits."
            full = full_path(target) if target else None
            if full and (in_git_metadata(full) or in_git_metadata(target)):
                return GIT_WRITE_REFUSED.format(path=target)
            if not (auto or s["mode"] == "accept_edits" or app.approvals.allowlisted("edit", str(full or ""))):
                if why := await ask_tool(app, sid, cwd, name, inp):
                    return why
            if full:
                app.changes.snapshot(sid, full)  # for the Changes card's diff and revert
                if tool_use_id:
                    proposed_edits[tool_use_id] = full
            return allowed
        if name == "Bash" and s["mode"] == "plan":
            return "Plan only mode: no commands."
        if auto:
            from .auto_mode import always_ask_reason

            # Bulk deletes and history-rewriting git commands always ask the user in Auto, never
            # Claude Code's classifier.
            if name == "Bash" and (why := always_ask_reason(str(inp.get("command", "")), str(cwd))):
                return await ask_tool(app, sid, cwd, name, inp, why)
            # Reads, in-project edits and the project's own tools are allowed outright, so Claude Code's
            # classifier never turns routine work into a card (auto_fast_path; anything unproven still defers).
            if name == "Bash" and (getattr(app.config, "modes", None) or {}).get("auto_fast_path", True) not in (
                    False, "false", "off", 0):
                from .auto_fast_path import fast_path_reason

                if fast_path_reason(str(inp.get("command", "")), str(cwd)):
                    return None
            return DEFER
        if name == "Bash" and app.approvals.allowlisted("run_command", inp.get("command", "")):
            return None
        return await ask_tool(app, sid, cwd, name, inp)

    async def gate(name: str, inp: dict, tool_use_id: str | None) -> str | None:
        try:
            return await _gate(name, inp, tool_use_id)
        except Exception:  # noqa: BLE001  fail closed: never hand Claude Code an error instead of a decision
            log.exception("Claude Code gate failed for %s", name)
            return f"GameDevWorkstation could not check this {name} call, so it was refused."

    gate.policy_refusal = policy_refusal  # type: ignore[attr-defined]
    return gate


class Harnesses:
    def __init__(self, app: "AppState"):
        self.app = app

    async def run(self, session: dict) -> None:
        with self.app.usage.scope(session["id"]):
            await self._run(session)

    async def _run(self, session: dict) -> None:
        h = session["harness"]
        if h == "agent_sdk":
            await self._agent_sdk(session)
        elif h == "codex_cli":
            await self._codex_cli(session)
        elif h == "claude_code" and (cc := self.app.extensions.get("claude_code")) is not None:
            await cc.run_turn(session)  # type: ignore[attr-defined]  # features/claude_code.py
        else:
            raise ValueError(f"unknown harness {h}")

    def _last_user(self, sid: str) -> Message:
        msgs = self.app.store.messages(sid, include_compacted=False)
        for m in reversed(msgs):
            if m.role == "user" and not m.meta.get("tool_results"):
                return m
        raise RuntimeError("No user message to answer")

    def _recap(self, sid: str, before: Message) -> str:
        """A bounded text recap of the visible history before `before` (the message being answered),
        for a provider thread that hasn't seen it: a copy or fork, a harness switch, a failed resume."""
        lines: list[str] = []
        for m in self.app.store.messages(sid, include_compacted=False):
            if m.id == before.id:
                break
            if m.meta.get("tool_results") or m.meta.get("error") or m.meta.get("notice"):
                continue  # app notes ("reply hit the output limit") are for the user, never the model
            if txt := m.text().strip():
                if m.meta.get("summary"):
                    lines.append(f"summary of earlier turns: {txt[:RECAP_SUMMARY_CHARS]}")
                else:
                    lines.append(f"{m.role}: {txt[:RECAP_MESSAGE_CHARS]}")
        return "\n".join(lines[-RECAP_MESSAGES:])[-RECAP_MAX_CHARS:]

    def _prompt(self, sid: str, recap: bool) -> str:
        """The text sent for this turn: the last user message, after a recap when `recap` and
        there is earlier history."""
        last = self._last_user(sid)
        prompt = _prompt_text(last)
        if recap and (r := self._recap(sid, last)):
            return f"Earlier in this conversation:\n{r}\n\nNow: {prompt}"
        return prompt

    # ------------------------------------------------------------ claude agent sdk

    async def _agent_sdk(self, s: dict) -> None:
        try:
            from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, HookMatcher, PermissionResultAllow,
                                          PermissionResultDeny, ResultMessage, UserMessage, query)
            from claude_agent_sdk import TextBlock as SText, ThinkingBlock as SThink, ToolResultBlock as SResult, \
                ToolUseBlock as SUse
        except ImportError as e:
            raise RuntimeError("The Claude Agent SDK isn't installed (uv sync --extra agent-sdk).") from e
        app, sid = self.app, s["id"]
        s = {**s, "model": app.config.resolve(s["model"])}  # a tier key never reaches the SDK or pricing
        app.usage.check(sid)
        effort, token = await app.runner._effective_effort(s)
        if effort == "cancel":
            app.store.add_message(sid, Message.assistant("Cancelled: effort above high wasn't approved."))
            return
        mcfg = app.config.model(s["model"])
        resume = s["settings"].get("agent_sdk_session")
        prompt = self._prompt(sid, recap=not resume)  # a new SDK session hasn't seen the earlier turns
        cwd = _cwd(s)
        proposed_edits: dict[str, Path] = {}
        touched: list[Path] = []
        gate = make_gate(app, lambda: s, cwd, proposed_edits)

        async def pre_tool_use(data: Any, tool_use_id: str | None, _ctx: Any) -> dict:
            name = data.get("tool_name", "")
            if name in DEFERRED_SDK_TOOLS:
                if why := gate.policy_refusal(name):  # the tool policy applies to deferred tools too
                    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                   "permissionDecisionReason": why}}
                return {}  # no say: the CLI's own rules, then can_use_tool (which asks), decide
            # Guardrails first (halt, decoys, taint gate, harness files), then advice: a steering deny must not wait on
            # an approval card the gate would raise.
            if why := await guardrails.pre_tool(app, sid, name, data.get("tool_input") or {}, cwd=cwd,
                                                policy=gate.policy_refusal):
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                               "permissionDecisionReason": why}}
            deny, ctx = tool_advice(app, s, sid, name, data.get("tool_input") or {})
            if deny:
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                               "permissionDecisionReason": deny}}
            why = await gate(name, data.get("tool_input") or {}, tool_use_id or data.get("tool_use_id"))
            if why == DEFER:
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": ctx}} if ctx else {}
            out: dict[str, Any] = {"hookEventName": "PreToolUse", "permissionDecision": "deny" if why else "allow"}
            if why:
                out["permissionDecisionReason"] = why
            elif ctx:
                out["additionalContext"] = ctx
            return {"hookSpecificOutput": out}

        async def can_use_tool(name: str, inp: dict, ctx: Any):
            # The SDK calls this when Claude Code still needs a decision after its own checks.
            why = await gate(name, inp, getattr(ctx, "tool_use_id", None))
            if why == DEFER:
                why = await ask_tool(app, sid, cwd, name, inp)
            if why:
                return PermissionResultDeny(behavior="deny", message=why)
            return PermissionResultAllow(behavior="allow")

        async def prompt_stream() -> AsyncIterator[dict]:
            yield {"type": "user", "message": {"role": "user", "content": prompt}}

        env = dict(guardrails.env(app, sid))  # decoy secrets (fake variables), never real ones
        profile = app.config.profile_for(s, "anthropic")
        if key := get_key("anthropic", profile):
            env["ANTHROPIC_API_KEY"] = key
        from . import agent_launch
        from .claude_cli import find_cli

        # sandbox / egress proxy (+ a placeholder instead of the real key) / trash shims; raises LaunchRefused
        launch = agent_launch.prepare(app, sid, cwd, providers=("anthropic",), have_keys={"anthropic": bool(key)})
        env = launch.apply_env(env)
        sdk_cli: dict[str, Any] = {}
        if launch.profile is not None:
            real = find_cli(app.config)
            if not real:
                raise agent_launch.LaunchRefused("The agent sandbox needs the claude CLI's path, and it wasn't found.")
            sdk_cli["cli_path"] = launch.cli_path(real)
        app.usage.check(sid)
        left = app.usage.headroom(sid)
        # No settings files at all (setting_sources=[]): a project's .claude/settings.json can carry
        # permission allow rules, hooks, env and statusLine commands, and the agent can write that file.
        # Project MCP configs (.mcp.json) are ignored too (strict_mcp_config). CLAUDE.md still reaches
        # the model, read here and passed as the system prompt (text only, nothing runs from it).
        opts = ClaudeAgentOptions(
            model=s["model"], cwd=str(cwd), permission_mode=SDK_MODE.get(s["mode"], "default"),
            can_use_tool=can_use_tool, resume=resume, env=env,
            effort=None if effort == "none" else effort, max_budget_usd=None if left is None else max(left, 0.01),
            setting_sources=[], strict_mcp_config=True, system_prompt=_project_instructions(cwd), **sdk_cli,
            hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[pre_tool_use], timeout=HOOK_TIMEOUT_S,
                                              on_failure="block")]})
        pending_results: list[ToolResultBlock] = []
        uses: dict[str, tuple[str, dict]] = {}  # tool_use id -> (name, input), for the guardrails' result checks
        run_id = f"main:{sid}"
        check_effort(effort, token, run_id)
        span = start_harness_span(app, "agent_sdk", sid, run_id, s["model"], effort)
        t0 = time.monotonic()
        recorded = False
        outcome = "process_exit"
        try:
            async for m in query(prompt=prompt_stream(), options=opts):
                if isinstance(m, AssistantMessage):
                    if pending_results:
                        app.store.add_message(sid, Message(role="user", content=pending_results, meta={"tool_results": True}))
                        pending_results = []
                    blocks: list[Any] = []
                    for b in m.content:
                        if isinstance(b, SText):
                            blocks.append(TextBlock(text=b.text))
                        elif isinstance(b, SThink):
                            blocks.append(ThinkingBlock(thinking=b.thinking, signature=getattr(b, "signature", None),
                                                        provider="anthropic"))
                        elif isinstance(b, SUse):
                            blocks.append(ToolUseBlock(id=b.id, name=b.name, input=b.input))
                            uses[b.id] = (b.name, b.input if isinstance(b.input, dict) else {})
                            app.bus.publish("tool.started", {"tool_use_id": b.id, "name": b.name, "input": b.input}, sid)
                    if blocks:
                        app.store.add_message(sid, Message(role="assistant", content=blocks,
                                                           meta={"model": m.model, "effort": effort, "harness": "agent_sdk"}))
                elif isinstance(m, UserMessage) and isinstance(m.content, list):
                    for b in m.content:
                        if isinstance(b, SResult):
                            path = proposed_edits.pop(b.tool_use_id, None)
                            if path is not None and not b.is_error:
                                touched.append(path)
                            text = b.content if isinstance(b.content, str) else json.dumps(b.content)[:20000]
                            if (use := uses.pop(b.tool_use_id, None)) is not None:  # decoy in it? outside content?
                                guardrails.tool_result(app, sid, use[0], use[1], text, cwd=cwd)
                            pending_results.append(ToolResultBlock.text(b.tool_use_id, text or "(no output)",
                                                                        is_error=bool(b.is_error)))
                            app.bus.publish("tool.finished", {"tool_use_id": b.tool_use_id, "is_error": bool(b.is_error),
                                                              "output": (text or "")[:4000]}, sid)
                elif isinstance(m, ResultMessage) and not recorded:
                    if pending_results:
                        app.store.add_message(sid, Message(role="user", content=pending_results, meta={"tool_results": True}))
                        pending_results = []
                    u = m.usage or {}
                    usage = Usage(input_tokens=u.get("input_tokens", 0), output_tokens=u.get("output_tokens", 0),
                                  cache_read_tokens=u.get("cache_read_input_tokens", 0),
                                  cache_write_tokens=u.get("cache_creation_input_tokens", 0))
                    usage.cost_usd = m.total_cost_usd if m.total_cost_usd is not None else compute_cost(mcfg, usage)
                    chat_result(span, usage=usage if u else None)
                    span.end("error" if m.is_error else "ok")
                    recorded = True
                    app.usage.record(provider="anthropic", model=s["model"], usage=usage, session_id=sid, profile=profile,
                                     role="main", run_id=run_id, effort=effort,
                                     latency_ms=m.duration_ms or int((time.monotonic() - t0) * 1000),
                                     ok=not m.is_error)
                    app.store.update(sid, settings={"agent_sdk_session": m.session_id})
                    for f in dict.fromkeys(touched):
                        app.changes.notify(sid, f, "anthropic", s["model"])
                    if m.is_error and m.result:
                        app.store.add_message(sid, Message(role="assistant", content=[TextBlock(text=str(m.result))],
                                                           meta={"error": True, "error_kind": "harness"}))
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception:
            outcome = "error"
            raise
        finally:
            if not recorded:
                span.end(outcome)
                app.usage.record(provider="anthropic", model=s["model"], usage=Usage(), session_id=sid,
                                 profile=profile, run_id=run_id, effort=effort, ok=False, error_kind="unknown_usage",
                                 latency_ms=int((time.monotonic() - t0) * 1000))

    # ------------------------------------------------------------------- codex cli

    async def _codex_cli(self, s: dict) -> None:
        app, sid = self.app, s["id"]
        if not shutil.which("codex"):
            raise RuntimeError("The Codex CLI isn't installed (npm i -g @openai/codex).")
        app.usage.check(sid)
        cwd = _cwd(s)
        m = app.config.resolve(s["model"])
        model = m if app.config.model(m).provider == "openai" else app.config.resolve("codex.cli")
        effort, token = await app.runner._effective_effort(s)  # above high asks, like every other path
        if effort == "cancel":
            app.store.add_message(sid, Message.assistant("Cancelled: effort above high wasn't approved."))
            return
        if effort == "none":
            effort = "low"
        # Codex runs shell commands of its own choosing (sandboxed, but still commands), and shell commands
        # always ask unless allowlisted: once per turn in Ask and Accept edits. Plan runs read-only.
        # Codex CLI has no Auto mode, so Auto uses the same per-turn approval as Ask.
        if s["mode"] != "plan" and not app.approvals.allowlisted("codex_cli", str(cwd)):
            res = await app.approvals.ask(sid, "command", {
                "subject": "Codex CLI turn", "command": f"codex exec (sandbox: workspace-write) in {cwd}", "cwd": str(cwd)})
            if res["status"] != "approved":
                app.store.add_message(sid, Message.assistant("The Codex CLI turn was declined."))
                return
        sandbox = "read-only" if s["mode"] == "plan" else "workspace-write"
        thread = s["settings"].get("codex_thread")
        base = ["--json", "--skip-git-repo-check", "-m", model, "-c", f'model_reasoning_effort="{effort}"',
                "--sandbox", sandbox, "-C", str(cwd)]
        args = ["codex", "exec", *base, "resume", thread, "-"] if thread else ["codex", "exec", *base, "-"]
        # A new thread (copy, fork, harness switch) hasn't seen the earlier turns: recap them.
        code, thread_id, err = await self._codex_turn(s, args, self._prompt(sid, recap=not thread), model, effort,
                                                     approval_token=token)
        if code != 0 and thread:
            # Resume failed (old thread, CLI change): start fresh with a short recap.
            code, thread_id, err = await self._codex_turn(s, ["codex", "exec", *base, "-"],
                                                          self._prompt(sid, recap=True), model, effort,
                                                          approval_token=token)
        if thread_id:
            app.store.update(sid, settings={"codex_thread": thread_id})
        if code != 0:
            app.store.add_message(sid, Message(role="assistant", content=[TextBlock(text=f"Codex CLI exited {code}: {err[-800:]}")],
                                               meta={"error": True, "error_kind": "harness"}))

    async def _codex_turn(self, s: dict, args: list[str], prompt: str, model: str, effort: str,
                          *, approval_token: str | None = None) -> tuple[int, str | None, str]:
        app, sid = self.app, s["id"]
        env = {**os.environ, **guardrails.env(app, sid)}  # + decoy secrets (fake variables)
        profile = app.config.profile_for(s, "openai")
        if key := get_key("openai", profile):
            env["CODEX_API_KEY"] = key
        from . import agent_launch

        # sandbox / egress proxy (+ a placeholder instead of the real key) / trash shims; raises LaunchRefused
        launch = agent_launch.prepare(app, sid, _cwd(s), providers=("openai",), have_keys={"openai": bool(key)},
                                      read_only=agent_launch.codex_read_only(args))
        env = launch.apply_env(env)
        args = launch.wrap(agent_launch.codex_args(launch, args))
        app.usage.check(sid)
        run_id = f"main:{sid}"
        check_effort(effort, approval_token, run_id)
        tier = "codex.cli" if model == app.config.resolve("codex.cli") else None
        jid = app.jobs.start(sid, "codex_cli", f"Codex CLI turn · {app.config.label(model, tier)}",
                             {"model": model, "tier": tier})
        mcfg = app.config.model(model)
        span = start_harness_span(app, "codex_cli", sid, run_id, model, effort, job_id=jid)
        t0 = time.monotonic()
        recorded = False
        outcome = "process_exit"
        proc = None
        thread_id = None
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE, env=env, **NEW_GROUP,
                                                        limit=2**24)
            app.jobs.procs[jid] = proc
            assert proc.stdin and proc.stdout and proc.stderr
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            async for line in proc.stdout:
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                t, item = ev.get("type"), ev.get("item") or {}
                if t == "thread.started":
                    thread_id = ev.get("thread_id")
                elif t == "item.completed" and item.get("type") == "agent_message":
                    app.store.add_message(sid, Message(role="assistant", content=[TextBlock(text=item.get("text", ""))],
                                                       meta={"model": model, "effort": effort, "harness": "codex_cli"}))
                elif t == "item.completed" and item.get("type") in ("command_execution", "file_change", "mcp_tool_call", "web_search"):
                    tid = new_id("toolu_")
                    name = {"command_execution": "shell", "file_change": "edit_files"}.get(item["type"], item["type"])
                    inp = {"command": item.get("command")} if item["type"] == "command_execution" else {
                        k: v for k, v in item.items() if k not in ("id", "type", "status")}
                    out = item.get("aggregated_output") or item.get("status") or "done"
                    app.store.add_message(sid, Message(role="assistant", content=[ToolUseBlock(id=tid, name=name, input=inp)],
                                                       meta={"model": model, "harness": "codex_cli"}))
                    app.store.add_message(sid, Message(role="user", meta={"tool_results": True}, content=[
                        ToolResultBlock.text(tid, str(out)[:8000], is_error=item.get("exit_code") not in (None, 0))]))
                    app.jobs.log(jid, f"{name}: {json.dumps(inp)[:200]}\n")
                    guardrails.observed_call(app, sid, name, inp, str(out), cwd=_cwd(s))
                    if item["type"] == "file_change":
                        for ch in item.get("changes") or []:
                            fp = Path(ch.get("path", ""))
                            fp = fp if fp.is_absolute() else _cwd(s) / fp
                            app.changes.notify(sid, fp, "openai", model)  # indexes artifacts for Outputs
                        app.bus.publish("file.changed", {"path": str(_cwd(s))}, sid)
                elif t in ("turn.completed", "turn.failed") and not recorded:
                    u = ev.get("usage") or {}
                    cached = u.get("cached_input_tokens", 0)
                    usage = Usage(input_tokens=max(u.get("input_tokens", 0) - cached, 0), cache_read_tokens=cached,
                                  output_tokens=u.get("output_tokens", 0), reasoning_tokens=u.get("reasoning_output_tokens", 0))
                    usage.cost_usd = compute_cost(mcfg, usage)
                    ok = t == "turn.completed"
                    chat_result(span, usage=usage if u else None)
                    span.end("ok" if ok else "error")
                    recorded = True
                    app.usage.record(provider="openai", model=model, usage=usage, session_id=sid, role="main", profile=profile,
                                     run_id=run_id, effort=effort, ok=ok, error_kind="unknown_usage" if not ok and not u else None,
                                     latency_ms=int((time.monotonic() - t0) * 1000))
            await proc.wait()
            launch.after_run()
            err = (await proc.stderr.read()).decode("utf-8", errors="replace")
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception:
            outcome = "error"
            raise
        finally:
            app.jobs.procs.pop(jid, None)
            code = proc.returncode if proc is not None else None
            if not recorded:
                span.end(outcome)
            if proc is not None and code is None:  # cancellation or a store error
                from ..services import _kill_tree

                _kill_tree(proc)
            app.jobs.finish(jid, "cancelled" if outcome == "cancelled" else "done" if code == 0 else "failed",
                            exit_code=code)
            if not recorded:
                app.usage.record(provider="openai", model=model, usage=Usage(), session_id=sid, role="main",
                                 profile=profile, run_id=run_id, effort=effort, ok=False, error_kind="unknown_usage",
                                 latency_ms=int((time.monotonic() - t0) * 1000))
        return code or 0, thread_id, err


def register(app_: FastAPI, api: APIRouter, S: "AppState") -> None:
    S.extensions["harnesses"] = Harnesses(S)
