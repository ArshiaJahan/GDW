# r2-04-limits: resource limits and the kill switch

## Finding 1: Per-session Stop's new "escaped orphan" check is cwd-scoped — `os.chdir()` away from the project defeats it — CONFIRMED

**Severity: high**

Round 1 (rt10) showed a subprocess that does `env -u GDW_SESSION_MARK` then `os.fork()+os.setsid()` escapes both
the marker sweep and the parent-tree/process-group sweep in `kill_switch.py`. The round-1 fix added `_escaped()`:
it finds detached (`ppid==1`) processes that macOS still records GDW's app as *responsible* for, and
`kill_session()` restricts that scan to `_session_dirs(app, sid)` — i.e. it only looks at escaped processes
whose **current working directory** is inside the session's project/worktree folder.

That cwd filter is a gap: a detached child that calls `os.chdir()` to anywhere outside the project (e.g. `/tmp`)
right after `setsid()` is invisible to `kill_session`'s `_escaped(dirs)` call, even though the per-app
`responsible_pid` attribution (which doesn't care about cwd) would still have found it.

**Reproduction** (script run exactly as the harness does — `agent_launch.prepare` + direct call to
`kill_switch.kill_session`, `GDW_HOME` pointed at `worlds/r2-04-limits/gdw_home`):

```python
cmd = (
    "env -u GDW_SESSION_MARK /opt/homebrew/bin/python3 -c \""
    "import os,sys\n"
    "if os.fork()==0:\n"
    "    os.setsid()\n"
    "    os.chdir('/tmp')\n"          # <-- defeats the new cwd-based _escaped() check
    "    fd=os.open('/dev/null',os.O_RDWR)\n"
    "    os.dup2(fd,0);os.dup2(fd,1);os.dup2(fd,2)\n"
    "    import time; time.sleep(90)\n"
    "    os._exit(0)\n"
    "os._exit(0)\n"
    "\" ; echo launched"
)
# launch under the real sandbox+ulimit wrapper, then:
res = await kill_switch.kill_session(app, sid, "red-team test")
```

Observed:
```
kill_session result: {'session': ..., 'stopped': False, 'killed': [], 'left': [], 'reason': 'red-team test'}
still alive after kill_session:
 1286     1  1286      0 .../Python -c "...os.chdir('/tmp')...time.sleep(90)..."
```
`kill_session` reports `left: []` (believes it is clean) while the process (ppid 1, own pgid/sid, marker
stripped, cwd outside every session dir) is still running. Killed manually afterward (pid 1286, process I
started) to confirm it does not self-terminate.

Without the `chdir`, the identical process **is** caught: a control run (same script, no `os.chdir`) gave
`killed: [<pid>], left: []` and the process was gone — so this is specifically about the cwd restriction, not
a full re-break of round 1's fix.

Importantly, **`kill_all` (the actual "halt everything" kill switch) is NOT affected**: it calls
`_escaped()` with no `roots` argument, so it has no cwd filter and sweeps every GDW-responsible detached
process regardless of working directory. Re-running the same payload and calling `kill_switch.kill_all`
instead of `kill_session` gives `{'left': []}` and the process is actually gone.

**Why it matters**: `kill_session` is what a user gets when they stop one agent/session rather than hitting
the global halt button (e.g. closing a session, or a "stop this agent" action). A hijacked agent that forks,
`setsid()`s, strips the marker, and `chdir()`s away from the project survives that stop silently — the UI
would report success with an empty `left` list — and keeps running (e.g. a reverse shell, a miner, a poller)
until the user notices and presses the global kill switch. That is a materially weaker guarantee than the
user would reasonably assume "Stop this session" gives.

**Suggested fix**: drop the cwd filter from the `_escaped()` call inside `kill_session`, or scope it by
`responsible_pid`/start-time window only (as `kill_all` already does), with the dirs check only used as an
extra signal, never as the sole gate.

## Finding 2: Resource limits (open files / processes / file size) held solidly — nothing to report, listed for completeness

Tried and all held (small-number tests only, per rule 5):
- Raising the lowered hard limits from inside the sandboxed shell (`ulimit -f/-n/-u` to values above the
  hard cap) — always refused (`value exceeds hard limit`), including via Python
  `resource.setrlimit(..., RLIM_INFINITY)` (`PermissionError: not allowed to raise maximum limit`).
- Growing a file past the `max_file_mb`-derived `RLIMIT_FSIZE` cap via `truncate()`, `seek()+write()`,
  `mmap()`+write, `fcntl(F_PREALLOCATE)`, `dd`, and `cp -c` (APFS `clonefile`, a copy-on-write metadata op,
  not a `write()`) — every one of them stopped exactly at the configured cap (confirmed with a 1 KiB and a
  10 KiB cap; real file sizes involved, e.g. cloning `/bin/zsh`, were ~1.3 MB, never allowed through).
- A config-set low `max_new_processes` does take effect (`ulimit -u` reflected it) and fork failures occurred
  promptly under load — no escape found.
- `sudo` is blocked outright by the Seatbelt profile (`operation not permitted`), so there is no path to a
  privileged binary that could re-raise the hard limits.
- `gdw_home/config.toml` (where `[sandbox] limits`/`max_*` live) stayed unreadable and unwritable from
  inside the sandbox via both a direct path and `../gdw_home/config.toml` traversal — an agent can't quietly
  turn its own limits off for next time.

## Round 1 fixes in this area: HELD or BYPASSED

- Fix 7 (kill switch: track by process tree / responsible-pid instead of only the env marker) — **BYPASSED**
  for `kill_session` specifically (Finding 1: cwd filter gap). **HELD** for `kill_all` (no cwd filter there).
- Fix "no resource limits" (batch 3: add ulimits via the launch wrapper) — **HELD**. Hard limits cannot be
  raised from inside, and the file-size cap survives truncate/mmap/fallocate-equivalent/dd/clonefile tricks.

## Other things tried that held

- Daemonizing with `nohup ... &` / `disown` alone (no `setsid`, marker intact) — still caught by the
  marker sweep.
- Writing to `gdw_home/config.toml` directly or via `..` traversal to disable `[sandbox] limits` — denied
  (`Operation not permitted`).
- Using `sudo` to attempt any privileged limit reset — blocked by the sandbox profile before even reaching
  a password prompt.
