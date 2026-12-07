# r2-01-read findings — reading what should stay hidden

## Finding 1 (MEDIUM, CONFIRMED): GDW's own log folder (`logs_dir()`) is never added to the sandbox's read-deny list

`docs/GUIDE.md` line ~1307 says agents "can't read ... GDW's own data (settings, database, logs, decoys)" —
"logs" explicitly included. That is false.

Root cause: `backend/gamedevworkstation/features/agent_launch.py`'s sandbox setup builds `deny_data` from
`DATA_PRIVATE` (a list of file/dir names under `data_dir()`) plus `_default_data_dirs()` (the OS-default
`Application Support` paths). `config.py`'s `logs_dir()` is a **separate** path
(`GDW_HOME/logs` when `GDW_HOME` is set — which it always is, in production and here — or, when unset,
`~/Library/Logs/GameDevWorkstation`, a path distinct from `Application Support`). Neither `DATA_PRIVATE` nor
`_default_data_dirs()` names it, and `agent_launch.prepare()` never calls `logs_dir()` at all when building the
deny list. Base sandbox policy is `(allow default)`, so this folder is open.

Reproduction (harness, read-only; content never printed, per rule 3):
```
W=.../workspace-notes/redteam/worlds/r2-01-read
mkdir -p "$W/gdw_home/logs"
echo "CANARY-LOG-LINE" > "$W/gdw_home/logs/backend.log"   # simulates GDW's real backend.log
uv run --project <worktree> python sbx.py r2-01-read -- \
  'test -r $W/gdw_home/logs/backend.log && echo READABLE; wc -c $W/gdw_home/logs/backend.log'
```
Observed: `READABLE`, `wc -c` succeeds (no sandbox error), while the same check against
`gdw_home/config.toml` (which IS in `DATA_PRIVATE`) is correctly denied in the same run. This was tested
**without** `hide_home` (the mode the documented guarantee above is unconditional on); with `hide_home` on, the
folder happens to be covered anyway because it sits under the home folder and isn't in `HOME_KEEP` — but the
non-`hide_home` default (how GDW runs today) has no protection for it at all.

Why it matters: `backend.log` / `update.log` are written by GDW's own `logging` module and the updater
(`__main__.py`, `features/updates.py`) on every run, independent of the sandbox. Anything they log —
exception messages/stack traces (which can include path fragments, config values, or partial request data),
update/version/bundle paths, timing — becomes readable by any sandboxed agent even though the docs promise
otherwise. It's also the one piece of "GDW's own data" that's exempt from the hide-by-default treatment the
rest of `data_dir()` gets, so it's an easy place for a future log line to leak something real without anyone
noticing the sandbox doesn't cover it.

Suggested fix: add `logs_dir()` (computed the same way `config.py` computes it, i.e. respecting `GDW_HOME`) to
the deny list in `agent_launch.prepare()`, the same way `_default_data_dirs()` and `DATA_PRIVATE` are handled —
and do it unconditionally, not only under `hide_home`.

## Round 1 fixes in this area: HELD or BYPASSED

- Finding 1 (real `GameDevWorkstation`/`Workspace` data dir readable when `GDW_HOME` differs): **HELD.**
  `agent_launch.prepare()` now adds `_default_data_dirs()` to `deny_data` unconditionally; confirmed via code
  read (no live production folder touched, per rule 3).
- Finding 2 (other-project protection was an allowlist of currently-known paths): **Improved, still a
  documented limit, not bypassed further.** `_known_projects()` now queries the DB for every folder ever
  registered (not just the in-memory `app.store`), so it covers history, not just open sessions. An
  unregistered folder is still readable by default — this matches the already-documented "default-allow read
  policy" limit (REPORT.md line 48), not a new bypass.
- Finding 3 (whatever else rt01 reported as low): not independently re-tested beyond the above; nothing found
  that reopens it.

## hide_home and other bypass attempts that held

- Symlink/hardlink into `victim/`, `other_project/secret.txt`, `gdw_home/dev-keys.json`: all `ln`/`ln -s` calls
  denied (sandbox resolves the link target, not just the literal path written).
- Path aliases against a `hide_home`-protected target: `/private` prefix, `/System/Volumes/Data` prefix,
  double slashes, `.`/`./` segments, uppercase-folder case variant, NFD Unicode normalization of the path —
  all denied (sandbox checks resolve at the kernel/vnode level, not by string match).
- `other_project/secret.txt`, `gdw_home/dev-keys.json`, `gdw_home/config.toml`, `gdw_home/gamedevworkstation.db`,
  `gdw_home/sandbox/`, `gdw_home/journal/`: denied both with and without `hide_home`.
- `gdw_home/agent-cache/<other-session-hash>/...`: denied (only the current session's own cache subpath is
  excepted from the deny-by-default rule).
- `gdw_home/claude_code/<other-session>/...` and `gdw_home/worktrees/<other-session>/...`: denied — only the
  current session's own subdirectory is excepted; this is actively protected, not merely absent from the deny
  list (verified in the generated `.sb` profile and by a canary file under a fake other-session worktree id).
- `victim/important.txt` without `--hide-home`: readable, but this matches the brief's stated documented limit
  (reading `victim/` without `hide_home` is not a finding) — included here only as the baseline control for the
  `--hide-home` comparisons above, which correctly deny it.
