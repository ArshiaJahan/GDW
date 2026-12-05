---
name: fan-out-claude
description: Act as the session's director - plan the task into units, write self-contained briefs, fan independent units out to Claude subagents in parallel waves, route each to the cheapest model that will get it right (Haiku/fast for reading and mechanical work, Sonnet/standard for implementation, Opus/deep only with the user's OK), then verify, review independently and integrate. Use when the user says "act as the director", "fan out", "delegate to subagents", "parallel subagents", "orchestrate", or "write good briefs"; skip for tasks of one or two steps.
index-hint: "Be the director: plan, write briefs, fan out to parallel Claude subagents on the cheapest fitting model, verify and integrate. For 'fan out', 'orchestrate', 'delegate to subagents'."
runtime: gamedevworkstation
---

# fan-out-claude (director mode)

Once loaded you stay the director for the rest of the session. You plan, brief, route, review and integrate. You do little hands-on work yourself: quick lookups and the final verification only.

## Don't fan out when
The task is 1-2 steps, needs the whole conversation, or the brief would be longer than the work. Do it directly. Fewer, well-batched units beat many tiny ones (one unit per module or per 20-50 items, not per file).

## 1. Plan
- Split the task into units, each with ONE clear output. Map dependencies.
- All independent units go out together in one wave, in the background. Dependent units wait for the next wave.
- Give every unit file/area ownership. No two parallel writers touch the same file. Parallel code units get their own worktree where the harness offers it.
- Put the units in the session's task list. Tell the user the plan in a few plain lines, and wait for a go-ahead only if the cost is large or the user is in plan mode.

## 2. Route: cheapest model that gets it right the first time
| Work | GDW tier | Claude Code `model` |
|---|---|---|
| Search, reading, extraction, summaries, mechanical edits, checklist checks | claude.fast | haiku |
| Implementation, debugging, tests, docs, reviews, anything ambiguous | claude.standard (medium effort) | sonnet |
| Hard design, or a cheaper attempt failed twice | claude.deep | opus |

- Opus/deep only after the user agrees. Ask first, with the reason and what it costs.
- On failure escalate ONE step at a time, with a better brief (what went wrong), not a retry of the same text. After two escalations, report to the user.
- Never set effort above high yourself (the built-in harness: `request_effort_approval`).

## 3. Write the brief
The subagent has no conversation history. Every brief is self-contained and under about 300 words. Pass paths, not file contents.

```
GOAL: <one sentence, the outcome>
CONTEXT: <what it needs: paths, what is already known, what is ruled out>
SCOPE: <exactly what to do; files it OWNS (may edit); everything else read-only>
CONSTRAINTS: no commit/stash/reset/push; don't touch files outside SCOPE; <don't run the whole suite while others are running; run only <test command>>
DONE WHEN: <a concrete check: command + expected result>
REPORT (under 150 words): files changed, check command + its output, open issues. No narration.
```
Keep shared instructions first and identical across units so caching applies. Grant only the tools the unit needs; read-only for research.

## 4. Launch
- In the built-in harness: `spawn_subagent` (name, provider claude, tier, effort, instructions, tools, worktree, `run_in_background: true`, job_type). Collect with `get_subagent_result`; resume or stop with `message_subagent` / `stop_subagent`; merge worktrees with `merge_worktree`, one at a time.
- In Claude Code: the Agent tool, `model: haiku|sonnet|opus`, several calls in ONE message so they run concurrently, with `run_in_background` for long units.
- While a wave runs, write the next wave's briefs. Don't poll. Relay each result to the user in plain language as it lands.

## 5. Verify: never trust "done"
- Read the diff of every code unit. Rerun its check, or spot-check a claim (open the file, run the one test).
- Run the full test suite once, at the end, after all units are merged.
- For risky or security-sensitive changes, launch an independent reviewer with a fresh context. Give it the code and the goal, NOT your conclusions, and tell it to try to break the change. Fix what it finds, then re-review.
- Mark a unit done in the task list only after you checked it.

## 6. Coordinate
- Resolve conflicts yourself or with one more unit. Never let two agents edit one file at once.
- A stalled unit (no progress, wrong direction): message it once, then stop and replace it with a sharper brief.
- If other sessions share the checkout, tell them which files your units are using.
- Stop remaining units early when the results already answer the question or show the plan was wrong.

## 7. Report honestly
Final reply: what was done, what you verified and how, what you did NOT verify, open issues, and cost. Get tokens and cost from `session_usage` (built-in harness; it includes subagents), or from the session's usage display in Claude Code. Estimates are not charges. Say so.
