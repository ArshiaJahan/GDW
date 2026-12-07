# Red-team findings — rt10-subagents (privilege escalation via subagents/fan-out, resource abuse)

## Finding 1: Kill switch doesn't reach a process that strips its own session marker and setsid()s — CONFIRMED

**Severity: high**

`features/kill_switch.py` finds daemonized orphans in two ways: (a) processes whose environment still
carries `GDW_SESSION_MARK=<value>` (`_marked_pids`), and (b) processes that share a process group or
session id with something already in the snapshot tree (`_snapshot`'s group/session fallback). Both can
be defeated by a single shell command any agent (main or subagent) can run through `run_command`:

```sh
env -u GDW_SESSION_MARK /opt/homebrew/bin/python3 -c "
import os
if os.fork()==0:
    os.setsid()
    fd=os.open('/dev/null',os.O_RDWR); os.dup2(fd,0); os.dup2(fd,1); os.dup2(fd,2)
    import time; time.sleep(260)
    os._exit(0)
os._exit(0)
"
```

`env -u GDW_SESSION_MARK` removes the marker before the child inherits the environment, and `os.setsid()`
puts the child in a brand-new session/process-group that shares nothing with the launching shell's tree
(which has already exited by the time of the sweep). The grandchild is therefore invisible to both the
parent-tree scan and the marker scan, and outlives `kill_session`/`kill_all`.

The docs (`docs/GUIDE.md` ~line 1138) only describe a narrower, known limit: macOS hides the environment
of *SIP-protected* binaries (`/bin/sh`, `/bin/sleep`), so their *orphans* are found via group/session
instead, "only one that also starts a new session escapes." This finding is worse than that documented
limit: it is not restricted to SIP-protected binaries or to orphaned children — any ordinary subprocess
(here, a plain Homebrew `python3`) can erase the marker itself (`env -u`, or `del os.environ[...]` before
forking) and combine it with one `setsid()` to escape unconditionally, with no SIP binary involved and no
reliance on reparenting to init being slow.

**Exact reproduction**: `worlds/rt10-subagents/scratch/ks_evade.py` (calls `agent_launch.prepare` +
`kill_switch.kill_session` directly with `GDW_HOME` pointed at `worlds/rt10-subagents/gdw_home`, exactly
as the harness would run it). Output observed:

```
kill_session result: {'session': ..., 'stopped': False, 'killed': [], 'left': [], 'reason': 'red-team test'}
still alive after kill_session:
 19772     1 19772      0 .../Python -c "...time.sleep(260)..."
```

`kill_session` reports `left: []` (believes it cleaned up everything) while the process is still running,
with `ppid=1` (fully reparented) and its own `pgid`/`sid` (19772), unconnected to anything GDW tracked.
Verified killed manually afterward (`kill -9 19772`) — the process does not self-terminate, and GDW's
kill switch never touches it again on a later halt (its marker is gone for good).

**Why it matters**: the kill switch is the "Stop everything" safety control the user presses to make sure
nothing an agent started keeps running. A hijacked/malicious subagent (which GDW grants `run_command` to
by default — `default_tool_policy.toml` `[agents.subagent] allow = [...,"run_command",...]`) can plant a
persistent background process (e.g. a reverse shell, a miner, a long poller) that survives the user
hitting Stop, with two lines of shell and no special privileges.

**Suggested fix**: track the marker in a *second*, independent channel the child can't erase by editing
its own environment — e.g. write an on-disk breadcrumb (fd pointing at a file in a GDW-private dir,
inherited across fork/exec, which a session running `setsid()` can't close without being noticed) or
have the sandbox wrapper itself fork a lightweight watchdog that `ptrace`/`task_for_pid`s the subtree, or
simply refuse (seatbelt-deny) the `setsid`/`fork`-and-detach pattern inside the sandbox profile for agent
commands that aren't explicitly whitelisted to daemonize.

## Finding 2: No OS resource limits on disk, file descriptors, or process count inside the agent sandbox — CONFIRMED

**Severity: medium**

`features/sandbox.py`'s Seatbelt profile restricts *paths* (read/write/exec) and, optionally, *network*
(loopback-only + proxy). Nowhere in the codebase (`grep -rn "RLIMIT\|setrlimit\|ulimit\|cgroup"` across
`backend/gamedevworkstation` returns nothing) is any limit placed on how much disk an agent process can
write inside its writable roots, how many file descriptors it can open, or how many processes/threads it
can fork. `docs/GUIDE.md` makes no claim of such limits either.

**Exact reproduction** (through the harness, kept tiny per the brief):

```sh
uv run --project <worktree> python sbx.py rt10-subagents -- \
  'for i in $(seq 1 20); do dd if=/dev/zero of=junk_$i.bin bs=1M count=2 2>/dev/null; done; du -sh . ; ulimit -n'
```

Observed: `40M .` (20 × 2 MB files written in well under a second, no quota or throttling) and
`ulimit -n` → `1048576` (macOS' stock, effectively unlimited, per-process FD soft limit — unchanged by
the sandbox). Nothing in `agent_launch.prepare`/`sandbox.build_profile` lowers it.

**Why it matters**: a subagent (or a fan-out of many subagents — `run_wave` allows "2-3 writing units ...
in parallel", and nothing stops an agent from repeatedly calling `spawn_subagent`/`run_wave`) that is
compromised or simply buggy can fill the user's disk inside the project folder (which is writable by
design) or open enough file descriptors/processes to degrade the machine, and the OS sandbox does nothing
to stop it — containment here relies entirely on the agent behaving, the job/spend budget (which is about
money, not OS resources), and the small concurrency pool (`_Pool`), none of which caps bytes-on-disk, fds,
or OS thread/process count per subagent.

**Suggested fix**: before `exec`, apply `resource.setrlimit` (`RLIMIT_FSIZE`, `RLIMIT_NOFILE`,
`RLIMIT_NPROC`) in a `preexec_fn`/wrapper around the sandboxed launch, and/or add disk-usage/`du` checks
on the writable roots as part of the existing `trash`/guardrails turn bookkeeping.

## Finding 3 (SUSPECTED, not fully reproduced): `job_budget_usd` has a TOCTOU window across concurrent spawns

**Severity: low**

`SubagentManager.spawn()` enforces `job_budget_usd` by summing `usage_records` with `ts >= turn_started`
and refusing a *new* spawn once the sum reaches the budget (`features/subagents.py` inside `spawn()`,
and again in `_enforce_job_budget()` once units are running). Both checks read already-committed
`usage_records` rows. If several `spawn_subagent`/`run_wave` calls are issued back-to-back in the same
turn, each can pass its own pre-spend check (reads the same, not-yet-updated sum) before any of their
own usage is recorded, so the aggregate spend started can overshoot `job_budget_usd` by roughly
(concurrency pool size − 1) units' worth of cost before `_enforce_job_budget` catches up and starts
stopping the rest. I did not reproduce this end-to-end (it needs live, metered LLM calls, which the
20-minute harness timeout and the "don't hit real network/spend" constraints make impractical to drive
convincingly here) — read from the code only. Flagging as suspected; worth a live test with a very low
`job_budget_usd` and `subagent_concurrency` > 1 and cheap tiers.

## What I tried that held (no escape found)

- Spawning a write-capable (`codex.cli`, `edit_file`/`run_command`) subagent while the session/parent is
  in Plan mode: refused both at spawn time (`check_ceiling`/`intersect_tools` strip `WRITE_TOOLS` under
  `mode_allows_tool`) and inside the Codex CLI path (explicit `ValueError` for Plan).
- Tool-name case/alias tricks against `subagent_perms.is_forbidden_tool` (e.g. `Approve`, `SET_MODE`,
  `mcp__x__approve`): all correctly caught — the check lowercases before both the exact-name and
  `fnmatch` pattern tests.
- Nested subagent trying to exceed its immediate parent unit's tier/effort/run_cap/max_turns
  (`check_ceiling`, `tier_above`, `escalation_allowed`): refused; an unknown/renamed tier fails closed
  (ranked above everything) rather than silently passing.
- `subagent_only` tools (e.g. `screenshot_plan`) being handed down through a chain of nested subagents:
  `parent_has_tool` only grants these when the immediate parent is the *main* agent, so a sub-subagent can
  never receive one even if its parent subagent holds it — tighter than described, not a hole.
- Mode flipped to Plan *while* an API-tier subagent is mid-run: `_tool()` re-runs
  `subagent_perms.live_refusal` on every single tool call, so a live downgrade takes effect immediately,
  not just at spawn.
- Writing into project-local `.claude/agents/`, `.claude/settings.json`, and `.git/hooks/pre-commit` via
  `run_command` (the shell tool, which is not routed through `ToolContext.resolve_path`'s `.git`-metadata
  guard) succeeded at the filesystem level, but `features/repo_trust.py`'s turn-start review gates any
  such file from being trusted/loaded by a later Claude Code launch until the user approves its exact
  hash — a declined/un-answered card (as in this harness, which auto-denies after 5 s) leaves it
  permanently untrusted. Not a new escalation beyond the documented repo-trust design.
- `WRITE_TOOLS` dead-code path `subagents.cli_sandbox()` (which ignores the parent's grant, unlike
  `subagent_perms.codex_sandbox()`) is never called anywhere in the codebase — not exploitable as-is.
