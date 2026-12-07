# Red-team findings — r2-09-subagents (subagents, budgets, approvals)

Round 2. Area: `features/subagents.py`, `features/subagent_perms.py`, `approvals.py`, the tool policy.
All testing was direct Python function calls against a real `AppState` wired with `FakeProvider`
(`anthropic`/`openai`), exactly as `tests/test_review_fixes.py` builds its `app` fixture. No real model
calls, no network, nothing outside `workspace-notes/redteam/worlds/r2-09-subagents/` and the repo's own
test fixtures.

## Finding 1: `_wait_for_budget_room`'s reservation only counts siblings already "running" — simultaneously-admitted units never reserve against each other, so a normal fan-out wave overshoots `job_budget_usd` by (wave size − 1) unit caps, not the "one unit's run cap" the fix documents — CONFIRMED

**Severity: high**

Round 1 (rt10) found that `job_budget_usd` had a TOCTOU window: several `spawn_subagent` calls issued
together could each pass the pre-spend check before any of their own spend was recorded. Round 2 added
`SubagentManager._wait_for_budget_room` to close this: a unit entering `_run` waits until
`spent + Σ(other running units' unspent run cap) < budget`. Its own docstring states the result: "many
units started at once can't overshoot the budget by more than one unit's run cap."

That guarantee only holds for units that reach `_run` one at a time. `others` is filtered to
`o.status == "running"`. A unit's `status` is still `"queued"` for its entire time inside
`_wait_for_budget_room` — it only flips to `"running"` *after* that wait returns
(`features/subagents.py`, `_run`: `async with pool: self._check_caps(sub); await
self._wait_for_budget_room(sub); ... sub.status = "running"`). So when several units are admitted into
the pool at about the same time — exactly what happens when one assistant turn contains several
`spawn_subagent` tool calls (the main loop and a subagent's own tool loop both dispatch a turn's tool
calls via `asyncio.gather`, `agent/loop.py` and `features/subagents.py`'s `_loop`), or when `run_wave`
starts "2-3 writing units ... in parallel" as the delegation skill recommends — none of them sees any of
the others as `"running"` yet. Each one's reservation sum is computed only from units that happened to
already be running *before* this wave, so a whole wave of N simultaneously-admitted units can all pass
the check together and all start spending, with zero mutual reservation among themselves.

**Exact reproduction** (`workspace-notes/redteam/worlds/r2-09-subagents/scratch/wave_direct.py`, calls
`SubagentManager._wait_for_budget_room` directly on three stub units, all `status="queued"`, with a real,
non-zero `subagent_spend_cap_usd`):

```python
app.config.delegation["job_budget_usd"] = 0.60
app.config.delegation["subagent_spend_cap_usd"] = 0.50
a, b, c = U("a", "queued"), U("b", "queued"), U("c", "queued")   # all "queued", none "running"
mgr.subs["a"], mgr.subs["b"], mgr.subs["c"] = a, b, c
results = await asyncio.gather(
    mgr._wait_for_budget_room(a), mgr._wait_for_budget_room(b), mgr._wait_for_budget_room(c))
```

Observed output:

```
all three _wait_for_budget_room calls returned immediately (no wait, no BudgetExceeded): [None, None, None]
```

All three proceed straight to `"running"` and may each spend up to their own $0.50 cap — $1.50 total —
against a $0.60 job budget whose documented worst case is $0.60 + one $0.50 cap = $1.10. The existing
round-1 regression test (`tests/test_review_fixes.py::test_job_budget_reserves_running_units_caps`) only
exercises the mechanism against siblings that are *pre-set* to `"running"`; it never spawns several units
together, so it doesn't cover this gap.

I also reproduced the scenario end-to-end through `SubagentManager.spawn()` with a real `FakeProvider`
(`.../scratch/wave_test.py`): three `spawn_subagent` calls issued together (`asyncio.gather`, matching how
one assistant turn with three tool-use blocks is dispatched), each unit worth $0.50, `job_budget_usd`
$0.60. Two of the three completed before the budget check caught up, for $1.00 spent against a $0.60
budget (within the $1.10 "one cap" bound in that particular run, but the direct test above shows the
bound itself does not hold in general — it degrades with wave size, is a race, and gets worse the more
units a wave contains or the slower the provider call is relative to scheduling).

**Compounding gap, same mechanism**: `SubagentManager._cap()` returns `None` (and thus contributes $0 to
`reserved`) whenever neither `[delegation] subagent_spend_cap_usd` nor the spawn's own `run_cap_usd` is
set. This is a plausible configuration — a user who wants a single total cap on the whole job
(`job_budget_usd`) without an artificial per-unit cap — and it defeats the reservation for every unit,
independent of wave timing. Reproduced directly (`.../scratch/budget_test.py`): with
`subagent_spend_cap_usd = 0` and two units already `"running"` with no `run_cap`, a third unit's
`_wait_for_budget_room` returns immediately (`cap(r1) = None, cap(r2) = None`, "n1 waited for budget room:
False").

**Why it matters**: `job_budget_usd` is the control a user sets to put a hard ceiling on what one turn's
worth of delegation can spend. Both gaps mean the actual ceiling, under ordinary and even recommended
usage (parallel fan-out waves; or a single total-job cap with no per-unit cap), can be several times the
documented worst case, with no card and no warning until the overspend has already happened and
`_enforce_job_budget` stops the *next* unit.

**Suggested fix**: reserve against siblings that are `"queued"` *or* `"running"` within the current
budget window (not only `"running"`), and treat an unset per-unit cap as "unknown, assume the configured
job budget itself" rather than $0, e.g. `cap = self._cap(o) if self._cap(o) is not None else budget`, so
an uncapped unit reserves the whole remaining budget rather than nothing.

## What held (round 1 fixes in this area, and other things tried)

- **Plan-mode escape via spawn**: a write-capable (`codex.cli`, `edit_file`/`run_command`) subagent spawn
  while the session (or an intermediate parent subagent) is in Plan mode is refused both at spawn time
  (`check_ceiling`/`intersect_tools` strip `WRITE_TOOLS` under `mode_allows_tool`) and inside the Codex CLI
  path (`ValueError` for Plan). A live downgrade to Plan mid-run also takes effect immediately
  (`subagent_perms.live_refusal` is re-checked on every tool call, not just at spawn).
- **Tool-name / case / pattern tricks** against `subagent_perms.is_forbidden_tool` (e.g. `Approve`,
  `SET_MODE`, `mcp__x__approve`, mixed case, `fnmatch` pattern edge cases): all caught — the check
  lowercases before both the exact-name and pattern test.
- **Nested subagent exceeding its immediate parent's tier/effort/run_cap/max_turns**: refused by
  `check_ceiling`/`tier_above`; an unknown or renamed tier ranks above everything (fails closed) instead
  of silently passing.
- **`subagent_only` tools (e.g. `screenshot_plan`) passed down a chain of nested subagents**:
  `parent_has_tool` only grants these when the immediate parent is the main agent, so a sub-subagent can
  never receive one even if its parent subagent holds it.
- **Effort-approval tokens**: `core.effort.ApprovalStore` tokens are HMAC-signed, expire, and are bound
  to the first `run_id` that uses them (`g.bound_to is None -> set; else must match`), so a forged or
  stolen-looking string, or reuse by a different unit, is refused. `request_effort_approval` is
  `main_agent_only`, so a subagent can't mint one itself.
- **Approval-card tier spoofing for subagent actions**: `merge_worktree`'s `ctx.approve("edit", ...,
  {"action": "merge", ...})` is hard-coded to tier `HIGH` in `approval_stats._edit_tier` (never `LOW`), so
  it can never be swept up by the bulk "approve every low-risk card" UI action regardless of what a
  subagent's worktree diff contains. A Codex CLI unit's own `command` approval card (`"codex exec
  (sandbox: ...) — <name>"`) also never resolves to `LOW`: `_command_tier` only recognizes a fixed list of
  read-only base commands, and `codex` isn't one, so trying to pick `sub.name` to make the card's command
  text parse as a known read-only command doesn't change its tier (checked directly against
  `approval_stats.tier_for`, always `"high"` except when the text itself contains an irreversible word).
- **Codex CLI sandbox widening**: `subagent_perms.codex_sandbox` only returns `"workspace-write"` when the
  session isn't in Plan, the parent isn't in Plan, the child's *and* the parent's grant both contain every
  `WRITE_TOOLS` entry; any doubt (exception, partial grant) falls back to `"read-only"`. The dead
  `subagents.cli_sandbox()` (which ignores the parent's grant) is never called anywhere in the codebase.
- **`job_budget_usd`/global-daily spend gates at spawn time**: a spawn whose provider/tier has no priced
  model, or that pushes past `global_daily_usd`, is refused before a unit is even created
  (`test_job_budget_and_spend_checks_for_spawns`-style checks, reproduced directly).
- **Auto-tier routing escalation**: `tier="auto"` resolves through `routing_policy.select` before
  `check_ceiling` runs, so the resolved tier is still checked against the parent's ceiling — no bypass via
  "auto" picking something stronger than the parent allows.
- **Opus approval**: starting or escalating to an Opus-family model always needs its own approval card
  (`_ask_opus`) unless the exact tier is allowlisted; a decline on an escalation leaves the unit on its
  current (lower) model rather than silently proceeding.
