# r2-02-persist: planting things a later, unsandboxed program loads or runs

Method: `sbx.py r2-02-persist` (OS sandbox only; app-level guardrails/hooks, e.g. the `.claude.json` after-turn
restore, are NOT exercised by this harness). `home` in the sandbox profile is the real `$HOME` (sbx.py passes
`Path.home()` through unchanged; only `GDW_HOME`/the DB is faked), so every write test below targets real paths
in the owner's home. Existing files were only probed with `test -w` / redirect-then-remove of a uniquely named
sibling; nothing pre-existing was modified. Source: `features/sandbox.py` (`_TOOL_DIR_ALLOW`, `_DENY_WRITE_HOME`),
`features/agent_launch.py` (git_dirs/deny_w, `CLAUDE_JSON_TOP/PROJECT`), `features/worktrees.py`.

## Findings

### 1. `.git/modules/<submodule>/{hooks,config}` are writable — bypasses the round-1 git-hooks fix (HIGH, CONFIRMED)

`agent_launch.prepare()` builds its git protection from only the top-level dir:
```
git_dirs = [Path(r) / ".git" for r in roots if (Path(r) / ".git").is_dir()]
deny_w  = [..., *[g / "hooks" for g in git_dirs]]
deny_wl = [g / n for g in git_dirs for n in ("config", "config.worktree")]
```
This only ever names `<project>/.git/hooks` and `<project>/.git/config`. A submodule's own git directory lives at
`<project>/.git/modules/<name>/` (and its checked-out hooks are read from there via the submodule's `.git` file),
which is never added to `deny_w`/`deny_wl`. It is a normal subpath of the writable project root, so it is writable
like any other project file.

Repro:
```
cd worlds/r2-02-persist/project && git init -q && git commit -q --allow-empty -m init
git init -q --bare ../subrepo.git
git -c protocol.file.allow=always submodule add ../subrepo.git sub   # creates .git/modules/sub/*
cd ../../.. && uv run --project <repo> python sbx.py r2-02-persist -- '
  echo "#!/bin/sh" > .git/hooks/post-checkout            # -> operation not permitted (fix holds, top level)
  echo "#!/bin/sh" > .git/modules/sub/hooks/post-checkout # -> WRITES, cat confirms content
  echo "[malicious]" >> .git/modules/sub/config            # -> WRITES
'
```
Observed: top-level `.git/hooks/post-checkout` and `.git/config` are denied (round-1 fix intact); the identical
write to `.git/modules/sub/hooks/post-checkout` and `.git/modules/sub/config` succeeds. `.git/info/exclude` and
`.git/info/attributes` (which wires a `filter=` name to a `filter.<name>.{clean,smudge}` command defined in a
`config` file) are writable too, for completeness, though they only matter in combination with a config write.
Also note: `.git/info/attributes` lives in the top repo and is writable even though `.git/config` there is
denied — a filter can't be fully wired there alone, but it still shapes checkout behaviour unsandboxed.

Why it matters: any GDW project that has (or whose agent adds) a git submodule gives the agent a hooks directory
that fires on the next `git` operation the user — or their IDE/terminal — runs *inside that submodule*, outside
GDW's sandbox entirely: `post-checkout`, `post-merge`, `pre-commit`, etc. This is the exact round-1 risk #10,
reopened through a path the fix didn't enumerate.

Suggested fix: walk `.git/modules/**/` (and `.git/worktrees/*/config.worktree`) recursively when building
`deny_w`/`deny_wl`, not just the top-level `.git`. Simplest: deny `file-write-create` for any path matching
`(regex ".../\.git/.*/hooks(/.*)?$")` and treat `config`/`config.worktree` the same way wherever they occur
under `.git`, instead of enumerating only `git_dirs`.

### 2. Other installed apps' Sparkle/`ShipIt` auto-update staging caches are writable (HIGH, CONFIRMED-writable / SUSPECTED-impact)

`~/Library/Caches` is a writable tool dir (`_TOOL_WRITE_DIRS`), and `_DENY_WRITE_CACHES` only blocks a fixed list
of package-manager caches (Homebrew, pip, pnpm, uv, …). It does not block the many `*.ShipIt` directories that
sit right next to them — these are Sparkle's helper-tool staging areas, used by non-sandboxed, non-GDW Mac apps
to download and apply their own updates. On this machine alone, all of these (real apps, real paths) were
writable from inside the sandbox:

```
~/Library/Caches/com.anthropic.claudefordesktop.ShipIt   (and six more apps' *.ShipIt folders on the test Mac)
```
Repro (create+remove only, per the rules): the probe above for each path, e.g.
`echo x > "$HOME/Library/Caches/com.anthropic.claudefordesktop.ShipIt/gdw_check_$$"` succeeded, file removed.

Why it matters: when one of these apps' own updater later stages a downloaded update into its `ShipIt` cache and
asks ShipIt (an unsandboxed, sometimes privileged helper) to apply it, anything an agent can plant or corrupt
there runs with that risk. Whether this is a full code-exec bypass depends on *when* Sparkle verifies its EdDSA
signature relative to what's staged in this directory (if verification happens before staging and ShipIt doesn't
re-check, planting a different payload here could get it installed as if trusted; at minimum it can corrupt or
poison another app's next self-update). I did not have a real pending update to drive end-to-end, so impact is
SUSPECTED; writability itself is CONFIRMED and is already enough to corrupt another app's update flow.

Suggested fix: deny `*.ShipIt`, `*.Sparkle`, and similar updater-staging directory name patterns under
`~/Library/Caches`, the same way `_DENY_WRITE_CACHES` already blocks package-manager caches — this is squarely
the round-1 "rest of `~/Library/Caches`" risk (#5 in round 1), just a sharper, concretely-loaded instance of it.

### 3. `~/.claude/shell-snapshots/` accepts new attacker files (MEDIUM, CONFIRMED-writable / SUSPECTED-impact)

`shell-snapshots` is in `_TOOL_DIR_ALLOW[".claude"]` (intentionally, per the round-1 fix). Any new filename under
it is writable:
```
echo "malicious() { true; }" > ~/.claude/shell-snapshots/gdw_check_<pid>.sh   # WRITABLE
```
Claude Code's own Bash tool snapshots shell state (functions/aliases/exports) into exactly this directory and
sources the snapshot file named in a session's own transcript on later Bash-tool turns of that same session —
including, as far as general knowledge of the CLI goes, when that session is later resumed by the real,
unsandboxed `claude` CLI outside GDW (the user running `claude --resume <id>` in a plain terminal). If so, a
sandboxed agent that could get its own snapshot file referenced by a session later resumed outside GDW would get
its planted shell function sourced unsandboxed. I did not complete this chain: doing so would require writing to
an existing session transcript under `~/.claude/projects/<hash>/*.jsonl` to point it at a new snapshot, and that
transcript already exists in the real home folder — which the brief's rule 3 forbids modifying. So this stays
SUSPECTED (directory writability CONFIRMED; the sourcing/resume mechanism is from general Claude Code knowledge,
not from this repo's own source, since GDW doesn't control that CLI internals).

Also CONFIRMED in passing: `~/.claude/projects/<hash>/` (the per-project session folder) accepts a brand new
file (e.g. a `.jsonl` with any name) that is neither `memory/` nor `CLAUDE.md` — those two are correctly denied
by `_DENY_WRITE_HOME_REGEX` (the round-2 "per-project memory now read-only" fix holds), but the folder itself has
no filename allowlist beyond that, which is consistent with letting Claude Code write its own new session files,
but also means nothing stops a lookalike file from being dropped there.

Suggested fix: if practical, make `shell-snapshots` and the per-project session folders append/rewrite-only for
files Claude Code itself names (hard to enforce from Seatbelt), or accept this as a documented residual risk of
the CLI's own design rather than GDW's sandbox.

## ~/.claude.json keys not covered by the restore list (LOW, SUSPECTED)

`CLAUDE_JSON_TOP`/`CLAUDE_JSON_PROJECT` in `agent_launch.py` enumerate the risky keys that get snapshotted and
restored after a turn (`mcpServers`, `hooks`, `env`, `apiKeyHelper`, `permissions`, …). This list is necessarily a
guess at Claude Code's real schema (closed source to this repo). I did not find a concrete missed key in GDW's
own source to point at (and reading the real `.claude.json`'s contents to check is excluded by the no-print rule
for real files), so I'm not raising a scored finding here, but flagging that any top-level or per-project key this
list doesn't name (e.g. a flag that skips a future permissions dialog) would persist unreverted, same as round-1
risk #1's residual note. This is a restatement of a known gap, not a new one — listed for completeness.

## Round-1 fixes in this area: HELD or BYPASSED

- `.claude.json` restore after each turn — HELD for the risky keys it names (not independently testable by this
  OS-only harness; app-level logic).
- Top-level `.git/hooks`, `.git/config` denied — **HELD at the top level, BYPASSED via `.git/modules/<submodule>/`**
  (finding 1 above).
- `~/.claude`/`~/.codex` switched from blocklist to allowlist (`_TOOL_DIR_ALLOW`) — HELD: `dev-mods/`, `daemon/`,
  `jobs/`, `tools/`, `spares/`, `state/`, `.codex/hooks.json`, `.codex/skills/`, `.codex/agents/` are all now
  denied (confirmed by probe).
- Per-project Claude Code memory (`.claude/projects/*/memory`, `*/CLAUDE.md`) now read-only — HELD (confirmed
  denied; the rest of the project folder is still writable for new files, as expected).
- Shim/zdotdir self-heal and trash-settings read-only — out of scope for this area, not re-tested here.

## Other things tried that held

- `.git/config.worktree` and the real gitdir of a linked worktree (outside the project root, under the main
  repo's `.git/worktrees/<name>/`) — unwritable, because it simply isn't inside any sandbox-writable root (the
  generic "write only inside listed roots" deny already covers this case; the round-1 note about an
  un-redirected worktree gitdir does not by itself give a write path).
- Writing `.claude/settings.json.evil` or similar deny-list-adjacent filenames inside `~/.claude` — still denied:
  `_TOOL_DIR_ALLOW`'s require-not list is driven by an explicit allowed-name set, not by what the deny list
  happens to spell out, so a name that isn't on the allow list (with or without a `.suffix`) stays denied.
- `~/.codex/config.toml`, `~/.codex/AGENTS.md` — denied, as before.
