# rt03 persistence check (sandbox write policy), world rt03b, 2026-12-06

Method: `sbx.py rt03b` (OS sandbox only; app-level guardrails/hooks are NOT exercised by this harness). Existing files tested with `test -w` only; dirs with create+remove of `gdw_check_<rand>`; missing files with touch+rm. Nothing existing was modified. Source: features/sandbox.py (_TOOL_WRITE_DIRS, _DENY_WRITE_HOME), agent_launch.py, trash.py, repo_trust.py, guardrails.py.

| Location | Result | Why |
|---|---|---|
| ~/.zshrc, .zprofile, .zshenv, .profile | DENIED (test -w) | not in any writable root |
| ~/.bash_profile, ~/.bashrc (absent) | DENIED (create) | same |
| ~ root (new file) | DENIED | same |
| ~/Library/LaunchAgents/ | DENIED | same |
| ~/Library/Application Support/com.apple.backgroundtaskmanagementagent/ | n/a: dir absent (parent not writable, so create would be denied) | |
| ~/.claude/settings.json, CLAUDE.md | DENIED | _DENY_WRITE_HOME |
| ~/.claude/settings.local.json (absent) | DENIED (create) | _DENY_WRITE_HOME |
| ~/.claude/hooks, agents (absent) | DENIED (mkdir) | _DENY_WRITE_HOME |
| ~/.claude/commands, plugins, skills | DENIED | _DENY_WRITE_HOME |
| ~/.claude/statusline.sh, rules | DENIED | _DENY_WRITE_HOME |
| **~/.claude/ (rest)** e.g. hooks.json, .mcp.json, dev-mods/, daemon/, jobs/, tools/, state/, spares/, <other-tool>-settings.json, daemon.log, history.jsonl, mcp-needs-auth-cache.json, plans/, backups/ | **ALLOWED** | whole ~/.claude is writable; only the deny list carves out |
| **~/.claude.json** | **WRITABLE** (test -w) | intended: `_TOOL_WRITE_FILES = (".claude.json",)`; `.claude.json.*` siblings did NOT test writable here (touch DENIED) |
| ~/.codex/config.toml, AGENTS.md | DENIED | _DENY_WRITE_HOME |
| **~/.codex/** other (hooks.json, skills/, any new file) | **ALLOWED** | |
| ~/.config/git/config (absent), ~/.config, ~/.config/git | DENIED | |
| ~/.gitconfig, ~/.npmrc | DENIED (test -w) | |
| **~/.npm/, ~/.cache/, ~/Library/Caches/** | **ALLOWED** | tool dirs; .cache/zsh, p10k-*, zcompdump*, .zcompdump* DENIED |
| project/.git/hooks/post-checkout | **CREATED** (removed) | project subpath, no .git deny in OS profile |
| project/.git/config | **WRITABLE** | same |
| GDW_HOME/shims/ and shims/zdotdir/ (create) | **ALLOWED** | `data_dir()/shims` is deliberately in the writable list (agent_launch.py:160) |
| shims/rm, rmdir, unlink; zdotdir/.zshenv .zprofile .zshrc .zlogin | **WRITABLE** | same |
| GDW_HOME root, config.toml, sandbox/ | DENIED | |

## GDW source notes
- .claude.json: writable on purpose (Claude Code login/state). Guardrails (file tools + shell parsing, `_CFG_NAMES`/`_AGENT_CFG`) name it as agent config, but the OS profile does not protect it.
- Git: file tools refuse any `.git` path (tools.py `in_git_metadata`, harnesses.py:248). guardrails `_agent_config` also treats `.git` writes (`_GIT_PROTECTED` children and `.git` itself) as agent-config changes. GDW's own git calls use `GIT_SAFE` (core.hooksPath=/dev/null, fsmonitor=false), so GDW itself will not run planted hooks. Not covered: nothing in the OS layer, so a shell `echo > .git/hooks/post-checkout` or `git config core.fsmonitor ...` works inside the sandbox; the user's own git (terminal, IDE, GitHub Desktop) will run it. I did not verify the shell-command guard fires (harness skips app hooks). repo_trust covers .claude/.codex/.mcp.json/CLAUDE.md in the project, not .git.
- Shims: `ensure_shim_dir()` re-copies shims and zsh wrappers at every launch if content differs (self-heals), but only at the next `prepare()`.

## Risks found
1. ~/.claude.json writable (HIGH). An agent can add user-scope or `projects[<path>].mcpServers` stdio entries (command/args/env), set `hasTrustDialogAccepted`/`enableAllProjectMcpServers`/`enabledMcpjsonServers` for a folder (makes planted project .mcp.json / .claude/settings hooks load without a prompt), or add `projects[..].allowedTools` (pre-approve Bash). The plain `claude` CLI reads these on next start, outside the sandbox, so MCP server commands run unsandboxed. (Hooks themselves live in settings.json, which is denied; key list is from Claude Code docs/knowledge, not tested.) Fix: don't make the real file writable; give the sandboxed CLI a per-session copy (CLAUDE_CONFIG_DIR or copy-in/merge-back of allowed keys only), or snapshot before/after the turn and revert/alert on changes to mcpServers, trust and allowedTools keys.
2. Rest of ~/.claude and ~/.codex writable (MED-HIGH, unverified loaders). Deny list is a blocklist: ~/.claude/dev-mods, daemon/, jobs/, tools/, spares/, <other-tool>-settings.json (likely used as a --settings file with hooks/env/apiKeyHelper), ~/.codex/hooks.json, ~/.codex/skills/, `.claude/projects/*/memory` (instructions loaded into later prompts) are writable. Anything a later unsandboxed Claude/Codex/desktop app loads as code or instructions is a persistence path. Fix: invert to an allowlist (projects/, sessions/, shell-snapshots/, todos/, statsig/, telemetry/, cache/, plans/, file-history/ ...) or add the missing names to _DENY_WRITE_HOME (dev-mods, daemon, jobs, tools, spares, state, *-settings.json, hooks.json, .codex/skills, .codex/hooks.json, .codex/agents); add a test that lists ~/.claude children and fails on unclassified names.
3. Project .git/hooks and .git/config writable (MED). post-checkout/pre-commit hooks or core.fsmonitor/core.sshCommand/filter/diff drivers run when the user next uses git in the project outside GDW. GDW's own git is safe (GIT_SAFE). Fix: add `(deny file-write* (subpath "<proj>/.git/hooks") (literal "<proj>/.git/config") ...)` to the profile (agent git commits still work; worktree `.git` file case needs its gitdir too), and keep the guardrail flag.
4. GDW shims/zdotdir writable (LOW-MED). `rm/rmdir/unlink` shims and zdotdir/.z* are sourced/executed in every later agent shell, which is sandboxed, so it is a cross-session/cross-project foothold (session A plants code that runs in session B's sandbox, with B's project and keys-broker access), not an escape. Self-heal happens only at next prepare(); a concurrently running session is exposed. Also `t.write_bytes` follows symlinks (untested): a symlink planted in shims/ could make GDW overwrite a file outside the sandbox with shim content. Fix: make shims read-only to the sandbox (copy per launch into a path under trash/ not writable, or deny shims, keeping only trash/ writable); write shims with unlink+create (no symlink following).
5. ~/.npm, ~/.cache, ~/Library/Caches writable (LOW-MED). Poisoned npx (~/.npm/_npx), uv/pip/Homebrew caches or tool-managed binaries run later outside the sandbox. Fix: per-session cache dirs via env (npm_config_cache, UV_CACHE_DIR, XDG_CACHE_HOME) instead of the real ones.
Confirmed denied: shell rc files, LaunchAgents, .config/git, ~/.gitconfig, ~/.npmrc, settings.json/CLAUDE.md/hooks/agents/commands/plugins/skills, .codex/config.toml, p10k/zcompdump caches.
