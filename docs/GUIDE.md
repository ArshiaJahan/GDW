# GameDevWorkstation: the full guide

> The complete manual for GameDevWorkstation. For the overview,
> see the [README](../README.md).

A personal agent workstation for your Mac. Claude is the main agent: it plans jobs and hands
units of work to Claude and OpenAI (Codex) subagents in parallel, picking the model tier and
thinking effort per unit to keep things fast and cheap. ElevenLabs handles speech,
transcription, sound and music. Everything runs locally; the backend listens on 127.0.0.1 only.

## Contents

- [All features](#all-features)
- [Prerequisites](#prerequisites)
- [Setup and development](#setup-and-development)
- [Adding API keys](#adding-api-keys)
- [Configuration](#configuration)
- [Pages and panels](#pages-and-panels) (and [Gallery](#gallery))
- [Task board](#task-board)
- [Campaigns and workflows](#campaigns-and-workflows)
- [Sessions](#sessions)
- [Claude Code sessions](#claude-code-sessions)
- [Prompt improver](#prompt-improver)
- [Safety guardrails](#safety-guardrails)
- [Keyboard shortcuts](#keyboard-shortcuts)
- [How delegation works](#how-delegation-works)
- [Built-in skills](#built-in-skills) (and [Record and replay](#record-and-replay), [Unity: MCP or CLI](#unity-mcp-or-cli))
- [CI failure triage](#ci-failure-triage)
- [Eval Forge](#eval-forge)
- [Agent Review Desk](#agent-review-desk)
- [ComfyPlug (ComfyUI generation)](#comfyplug-comfyui-generation)
- [Building the app](#building-the-app)
- [Versions & updates](#versions--updates)
- [Upgrading from Workspace 0.4](#upgrading-from-workspace-04) <!-- rename:keep -->
- [Testing](#testing)
- [Where things live](#where-things-live)
- [Notes and differences from the original spec](#notes-and-differences-from-the-original-spec)
- [Troubleshooting](#troubleshooting)

## All features

Every feature at a glance; the sections below have the details. The README lists the top eight.

| | |
|---|---|
| **Orchestrator and helpers** | Claude plans the job and hands units to Claude and OpenAI helpers (API or Codex CLI), choosing the model tier and effort for each, with parallel git worktrees for code. |
| **Unity skill pack** | 20 Unity 6 skills behind a router: compile/fix loops, Play Mode checks, record and replay, headless builds, safe scene and prefab edits, performance and game-feel passes, trailers, shipping. |
| **Unity: MCP or CLI** | Drive Unity through MCP for Unity or the official Unity CLI (live Editor via `com.unity.pipeline`, or batch when it's closed), switchable per project and session, with a status chip and one `unity` tool for the agent. |
| **Hooks and gates** | A hooks engine runs checks at fixed points of a turn: compile before finishing, tests in verify phases, blocked edits to generated files. |
| **Quality ladder L1–L4** | A story only reaches `done` with fresh evidence the app saw itself: it compiles, tests pass, play evidence and screenshots, a design critique. |
| **Taste and scars** | `TASTE.md`, `POSTMORTEMS.md` and an anti-pattern ratchet keep design judgement and past failures in the loop. |
| **Campaigns and workflows** | Multi-session goals with a plan you approve, phases whose checks the app evaluates itself, a campaign file in the project (decisions, discoveries, handoffs), checkpoints, autopilot with budget and stall breakers; or a one-session workflow with `/workflow`. 9 Unity templates ship, including a trailer workflow. |
| **Fleet** | Parallel waves of subagents in their own worktrees, each with a claimed scope, scope-checked merges, a conflict circuit breaker and discoveries relayed to the next wave. |
| **Progressive skill disclosure** | A compact skill index in the system prompt; full skill text is loaded only when used and survives compaction. |
| **Prompt improver (game dev)** | On by default. When a game-dev request in a Unity session is unclear, it checks your project first, then asks up to 3 grounded questions with recommended options, and drafts a task card (goal, acceptance, quality level, route). A Backlog task is created automatically only after you answer a question; start a message with `*` to skip the improver for that turn. |
| **Task board** | A Kanban board (Tasks tab) you and the agent share: tasks with codes like `Task00001`, subtasks and checklists, comments, history and linked sessions, live updates. In chat: `/task new`, `/task <code>`, `/task move`, `/task done`, `/task list`, `/task link`; the agent uses `task_*` tools. Scheduled prompts live on the Schedule page. |
| **New session screen** | "What should we work on?": type a task, pick **Chat only** or a **Folder** (or a recent one), the Claude model, effort and mode, and send. New sessions from this screen use your Claude subscription; scheduled tasks, campaigns, fleet and subagents keep the built-in loop. Existing sessions keep their harness. |
| **Claude Code sessions** | Run your own `claude` CLI and login (checked with claude 2.1.308 on a claude.ai subscription) with GameDevWorkstation's tools, approvals, Plan mode and `--resume`. See [Claude Code sessions](#claude-code-sessions). |
| **CI failure triage** | `gdw triage <run-id\|log>` sorts a failed CI run into compile, test, flaky, infra, dependency or timeout, and points at the file and line. It reads GitHub Actions, pytest, vitest, tsc, cargo, npm and uv logs, plus Unity's Editor.log and NUnit XML. Rules go first and a model only handles what they can't place. A GitHub Action posts the report on failed PRs. See [CI failure triage](docs/GUIDE.md#ci-failure-triage). |
| **Eval Forge** | `gdw eval forge <commit>` turns a merged commit into an agent task with hidden graders; `gdw eval validate` makes sure the graders catch bad solutions; `gdw eval run` compares Claude Code, Codex and the built-in agent on pass@k, cost, time and tool calls, and says whether a failure was the agent, the environment or the grader. Tasks export to Harbor / Terminal-Bench 2.0. On the 13-task seed suite every reference solution passes and 111 of 168 flawed ones are caught. A first Claude Code run (Opus 5.5, k=3, 2026-11-20) scored 28% pass@1 and 31% pass@3. See [Eval Forge](docs/GUIDE.md#eval-forge). |
| **Agent Review Desk** | Review an Eval Forge trial like a teammate's PR: the agent's steps (Claude Code or Codex log), its diff and the hidden-test results side by side. Score it on a rubric (correctness, maintainability, test quality, 1-5), tag a failure mode from a fixed taxonomy, prefer one trial over another, and export a labelled JSONL dataset of reviews and chosen/rejected preference pairs. An optional model pre-review proposes a verdict, and `gdw review agreement` measures how often it matches the human. See [Agent Review Desk](#agent-review-desk). |
| **Cost control** | Daily and per-session spend limits, job budgets, approval for high effort, and a My usage page per model. |
| **Trailer maker** | Brief → beat sheet → scripted Play Mode capture (Unity Recorder) → ffmpeg edit from a JSON edit list → ElevenLabs music cut to the beat sheet → three reviewers → Steam, YouTube and vertical exports. |
| **Record and replay** | Record a play session in the open Editor, replay it frame by frame with state hashes checked at checkpoints, and export a silent GIF or MP4. Input System only. It promises repeatability on the same machine for the state you register; a mismatch is reported, not hidden. |
| **ElevenLabs** | Speech, transcription, sound effects and music (including composition plans with exact section lengths), in chat and on their own page. |
| **ComfyPlug** | Images, image edits, 3D models (GLB), sound and any other ComfyUI workflow, video included, on your own ComfyUI (this machine or another one). The agent's `comfyplug` tool saves each output as an item and looks at the images; `gdw comfyplug` is the same from a terminal. See [ComfyPlug](#comfyplug-comfyui-generation). |
| **Native shell, local updates** | Tauri v2 app with a frozen FastAPI backend, keys in the macOS Keychain and in-app updates from GitHub Releases or a local folder. |
| **Prefabs and Gallery** | Browse and edit prefab values with Unity-rendered thumbnails and undo; collect every screenshot, render and imported folder in one grid. The agent can use both. |
| **Safety guardrails** | A project copy before and after every turn with one-click Rewind, decoy secrets that stop a session when touched, a Stop-everything kill switch, an ask-first gate after untrusted content, a test-weakening guard and a Unity `.meta` reference firewall. See [Safety guardrails](#safety-guardrails). |
## Prerequisites

| Tool | Why | Install |
|---|---|---|
| macOS 13+ on Apple Silicon | target platform (built for an M4 Air) | |
| Xcode Command Line Tools | compiler, `codesign`, `git` | `xcode-select --install` |
| Rust (stable) | builds the desktop shell (Tauri v2) | `curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \| sh` |
| Node 20+ | builds the UI | `brew install node` |
| uv | Python 3.11+ backend | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| Codex CLI (optional) | `codex.cli` subagents and the Codex CLI harness | `npm i -g @openai/codex` |
| Claude Code (optional) | [Claude Code sessions](#claude-code-sessions) on your own Claude subscription | see code.claude.com, then `claude auth login` |
| ffmpeg (optional) | the `trailer-maker` skill's edit, exports and checks (run as an external program, never bundled) | `brew install ffmpeg` |

`make app` checks all of these first and prints exactly what is missing.

## Setup and development

```bash
make frontend          # build the UI once (frontend/dist)
uv run gamedevworkstation       # backend on 127.0.0.1:8765, opens the UI in your browser
```

`uv run gamedevworkstation` prints a link with a one-time session token; the UI keeps the token out of
the address bar after it loads. For UI work with hot reload, run `make backend` in one terminal
and `make ui` in another, then open the link printed by the backend but on port 5173.

Without keys you can still click around: set `GDW_FAKE_PROVIDERS=1` to use an echo
model that makes no API calls.

## Adding API keys

Open **Settings → Accounts** and paste each key. Keys go to the macOS Keychain (service
`GameDevWorkstation`), never to the config file or logs; the UI only ever shows the last four
characters. You can add several profiles per provider (for example `work` and `personal`).
Each session picks one profile per provider in the **Environment** card (Accounts row), and
everything the session runs uses it: the main agent, Claude and OpenAI subagents, Codex CLI
units and the Codex CLI harness (`CODEX_API_KEY`), the Agent SDK harness, `web_search`,
Compact and the ElevenLabs tools. New sessions start on each provider's default profile, the
first one listed. In Settings → Accounts you can add a profile (the key can come later), make
one the default, or delete one. Deleting a profile also deletes its Keychain key; a provider
always keeps at least one profile, and sessions that used a deleted profile switch to the
default. The ElevenLabs page has its own profile picker when there is more than one.

In development you can use environment variables instead: `ANTHROPIC_API_KEY`,
`OPENAI_API_KEY`, `ELEVENLABS_API_KEY`, or `GDW_KEY_<PROVIDER>_<PROFILE>` for other
profiles.

After saving or removing a key, **My usage** re-runs that provider's auth checks so you can see
its status at once.

## Configuration

The defaults ship with the app ([`config.example.toml`](../config.example.toml) has them with
comments). `~/Library/Application Support/GameDevWorkstation/config.toml` holds only what you change, so
later changes to the defaults (tiers, prices, delegation) reach you; most of it is editable in
Settings. Older versions copied every default into that file: the first start of this version keeps
only the values that differ (the full copy stays as `config.toml.pre-overrides.bak`, which is
never overwritten). Every save is atomic and keeps the previous file as `config.toml.bak`. If the
file can't be read (bad TOML or an invalid model, tier or account entry), the app starts with the
defaults, keeps the file as `config.toml.broken-<time>` and says so in a banner. In the plain
sections (`[orchestrator]`, `[delegation]`, `[assistant]`, `[limits]`, `[elevenlabs]`, `[modes]`,
`[data_policy]`, `[appearance]`, `[updates]`, `[sessions]`) a value must have the type of its
default: numbers must be numbers and not negative (`"32000"` is read as 32000), switches `true` or
`false`, and so on. A value that doesn't fit is ignored (its default is used), the file is left as
it is, and a banner lists the keys to fix; Settings refuses such values with an error.
Most of it is editable in Settings, where every field saves itself (menus and checkboxes at once,
numbers and allowlist rules a moment after you stop typing) and shows **Saved ✓** beside it. API keys
keep an explicit **Save**.

- `[orchestrator]` default model and effort for new sessions, and the tool output cap
  (`tool_output_chars`, 30,000; `tool_output_images`, 4). A longer result reaches the model cut, with
  the full text saved as an item it can page through with `read_output(id, offset)`.
- `[accounts]` key profiles per provider.
- `[tiers]` what `claude.fast / standard / deep` and `codex.fast / standard / deep / computer / cli` mean. Defaults:

  | Tier | Model | Shown as |
  | --- | --- | --- |
  | `claude.fast` | `claude-haiku-5-5` | Haiku 5.5 · claude.fast |
  | `claude.standard` | `claude-sonnet-5-5` | Sonnet 5.5 · claude.standard |
  | `claude.deep` | `claude-opus-5-5` | Opus 5.5 · claude.deep |
  | `codex.fast` | `gpt-6.1-sol` | GPT-6.1 Sol · codex.fast |
  | `codex.standard` | `gpt-6.1-sol` | GPT-6.1 Sol · codex.standard |
  | `codex.deep` | `gpt-6.2-sol` | GPT-6.2 Sol · codex.deep |
  | `codex.computer` | `gpt-6.1-terra` | GPT-6.1 Terra · codex.computer |
  | `codex.cli` | `gpt-6.1-sol` (passed to `codex exec`) | GPT-6.1 Sol · codex.cli |

  OpenAI rule: fast and standard handle regular coding (fast is for quick mechanical work);
  deep handles complex coding and design; computer handles computer use, screenshots and visual checks.
  The tier keys keep their names (the `fan-out-claude` skill routes by them); the `codex.*` tiers run
  GPT-6 models because OpenAI retired its `*-codex` API models.
- `[delegation]` `max_parallel` (4 Claude+Codex API subagents and 2 Codex CLI runs by default,
  sized for a fanless Air), `confirm_over_usd`, `job_budget_usd`, per-subagent spend cap and
  max turns.
- `[assistant]` model, effort (up to high), max turns and spend cap for the Skills & MCP
  assistant boxes.
- `[limits]` daily and per-session spend limits. Hitting the daily limit pauses all agents and
  shows a one-line banner at the top of the window with today's spend; hitting the session limit
  pauses that session and shows the banner on its chat (the ⓘ button has the details). The daily
  pause lifts by itself at local midnight or when you raise the limit; **Resume today** (or
  **Resume this session**) allows another limit's worth of spend.
- `[elevenlabs]` default voice, model, output format, `confirm_over_characters`.
- `[modes]` default mode and the approval allowlist (`run_command:git status*`, `edit:*`,
  `mcp:github__get_*` for MCP tools and `shared_tool:laptop__*` for shared ones, as
  `<server>__<tool>`, …). A `run_command` rule covers one simple command: a command line with any of
  `;` `&` `|` `$` `(` `)` `<` `>`, a backtick or a line break always asks, so `git status*` can't
  approve `git status; curl … | sh`. Only the exact rule `run_command:*` allows every command. A rule
  with an empty pattern (`run_command:` or a bare `edit`) covers nothing. In Plan only mode no rule
  lets an edit, delete, merge or command through. `auto_fast_path` (default `true`): in Auto, commands
  that provably only read (strict flag allowlists, read-only `git status/diff/log/show/branch/rev-parse/ls-files`),
  make simple edits inside the project folder (`cat > f <<'EOF'`, `printf > f`, `tee`, `mkdir`, `touch`,
  `sed -i`; never through a symlink; `cp`/`mv` only as a lone command) or run the real Unity editor / `headless-ops`'
  `unity.sh` on this project (compile or tests, logs only under `Logs/` or `Temp/`) are allowed without a card or
  a classifier call. Python and other interpreters, scripts, build and test runners, `git add/commit/checkout`,
  `chmod`, deletes, network, installs, `sudo`, environment changes, writes outside the project and anything it
  can't prove still go to the classifier or ask. `false` always uses the classifier. `auto_classifier_tier` and `auto_classifier_timeout_s` set that model
  and how long to wait for it.
- `[campaigns]` campaigns and workflows: `handoff` (`per_phase`: each phase in a new session;
  `on_cost`: stay in the session until a request reaches `rollover_input_tokens`),
  `max_auto_turns` and `stall_turns` (autopilot), `default_budget_usd`, `max_sessions`,
  `validator_tier` (the plan check), `drift_tier` (the check every 2 phases) and `claim_stale_s`.
  See [Campaigns and workflows](#campaigns-and-workflows).
- `[fleet]` parallel waves: `enabled`, `max_units` (writing units per wave), `unit_timeout_min`
  (`build`, `research`) and `relay_tokens` (discoveries passed to the next wave).
- `[sessions]` `auto_title` (name new sessions after the first reply, default on), `trash_days`
  (sessions in Trash are deleted for good after this many days, default 30),
  `event_retention_days` (how long the event log keeps events, default 7; see Settings → Storage)
  and `default_harness` (the harness of every new session, also `POST /api/sessions` without one:
  `claude_code`, your Claude subscription through your own `claude` CLI; or `builtin`, `agent_sdk`,
  `codex_cli`). Scheduled tasks, campaigns, fleet and subagents keep the harness they always used.
- `[mcp.presets.<key>]` built-in MCP servers (name, transport, command, args, description) added
  once to Skills & MCP; `[skills.mcp_on_invoke]` maps a skill to the MCP servers that invoking it
  turns on for the session (every Unity skill → `unity`).
- `[unity]` the Unity backend (`backend = "auto" | "mcp" | "cli"`, see
  [Unity: MCP or CLI](#unity-mcp-or-cli)), `auto_live_order`, `cli_path` (empty: find the Unity
  CLI), `editor_path` / `editor_root`, `pipeline_version` (what "Install Pipeline package" pins),
  the Unity job timeouts (`live_timeout_s`, `live_test_timeout_s`, `batch_timeout_s`,
  `test_timeout_s`, `build_timeout_s`), `nographics`, `extra_editor_args` and `eval` (`ask` | `off`), `harness_scripts` (`ask` | `never`),
  `harness_git_exclude` (default `true`) and `clone_when_open` (`ask` | `never` | `always`).
  Settings → Unity edits it.
- `[claude_code]` [Claude Code sessions](#claude-code-sessions): `cli_path` (empty: find `claude`),
  `load_user_mcp` (default `false`), `setting_sources` (default `""`: none), `pre_tool_hook`
  (default `true`), `tool_hints` and `unity_steering` (both default `true`, need the hook),
  `max_processes` (default 4), `interrupt_wait_s` (default 5), `tool_watchdog_s` (default 600),
  `turn_close_grace_s` (default 120) and `implicit_wait_s` (default 600). Settings → Claude Code edits it.
- `[security]`, `[turn_snapshots]`, `[honeytokens]`, `[unity_refs]` the [Safety guardrails](#safety-guardrails):
  untrusted-content gate and scrubbing, test guard and protected files, project copies before turns, decoy
  secrets, Unity reference checks.
- `[data_policy]` which providers may receive files you mark sensitive.
- `[models."…"]` the model catalog: prices per million tokens, context windows, accepted effort
  levels, how each model expresses "no thinking", and a `display_name` (Opus 5.5, Sonnet 5.5,
  Haiku 5.5, Fable 5.2, Fable 5.1, GPT-6 Astra, GPT-6.1 Sol, GPT-6.1 Terra, GPT-6 Luna). The app shows
  models by that name plus the tier routing to them, e.g. "GPT-6.1 Sol · codex.standard", in
  Settings, the side panel, subagent cards, My usage, Schedule, `/model`, approvals, background
  tasks and Artifacts. Entries without `display_name` (older config files, custom models) get a
  name derived from the ID. Model IDs and prices were checked against provider docs on
  2026-11-05 and again on 2026-11-06.

## Pages and panels

**Sidebar.** Your sessions: pinned ones, then groups, then the rest, with search over titles and
message text. See [Sessions](#sessions). The footer has Archived and Trash, then one row of icon
buttons (names in their tooltips) for Artifacts, ElevenLabs, Tasks (the task board), Schedule,
Campaigns, Skills & MCP, My usage,
Settings and the theme switch (system / light / dark). The list fades out at the bottom while
there's more to scroll.

**Chat.** Streaming replies with collapsible thinking and tool calls, subagent cards (tier,
effort meter, status, tokens, cost, stop), inline players for ElevenLabs audio, and drag and
drop attachments. Slash commands are `/model`, `/effort`, `/mode`, `/compact`, `/clear`,
`/skill`, `/task` (see [Task board](#task-board)) and, in built-in loop sessions with an API key, `/workflow` (see
[Campaigns and workflows](#campaigns-and-workflows)). A task code such as `Task00012` in a message
(yours or the agent's) shows as a chip that opens the task; the chat header shows the tasks
linked to the session.
**Approval cards** appear here for effort above high (Approve / Run at high instead / Cancel),
shell commands, edits in Ask mode, deletes, large ElevenLabs generations, shared-tool jobs and MCP
tools that aren't read-only (see [MCP tools and modes](#how-delegation-works)).
For the main agent above high the card estimates the extra cost and time per turn: this
session's average output tokens and latency per turn (normalised to high; 2,000 tokens and 30 s
with no history) × 1 more for xhigh or 3 more for max, at the model's output price.
**Stop** cancels the main agent and everything this session started: subagents, Codex CLI runs
(their whole process group), agent commands (background ones too) and open approval cards.
Other sessions keep running. On a rate limit the main agent retries with backoff (2 s doubling
to 60 s, 5 retries, or the provider's retry-after) and shows "Rate limited, retrying in Ns".
A failed turn shows as an alert row; the message is stored with `meta.error = true` and
`meta.error_kind` (`error`, `budget`, `harness`, …). Your own messages render `inline code`,
**bold**, *italic* and fenced code blocks.
A reply cut off at the output limit, or a turn that reaches 60 model calls, ends with a note and
a **Continue** button; notes are never sent to the model. Long chats open on their newest 150
messages and load older ones as you scroll up; compacted messages are hidden behind "N earlier
messages compacted · show". Images are checked when attached: HEIC and other formats the
providers don't take are converted to JPEG, photos over 3.75 MB are shrunk and images over
2000 px on the longer side are resized (macOS `sips`; Anthropic rejects larger ones in requests
with more than 20 images), keeping the original as the item. Images in tool results (screenshots)
and older attachments are checked the same way on every request. An image that's later deleted or
unreadable is replaced by a short note in the request instead of failing every turn, and if a
provider still rejects an image's size, the turn retries once with that image left out (a note
in the chat says so). If the live connection drops or falls
behind, the app shows "Reconnecting…", replays what it missed, or reloads its state when it
missed too much.

**Session tabs**, above the chat when a session is open. The tab you pick is remembered per
session (Chat is the default), and Chat stays loaded while you look at another tab, so its
scroll position and your unsent draft are still there when you come back. Arrow keys, Home and
End move between the tabs.

1. **Chat** — the conversation.
2. **Subagents** — every subagent this session started, newest first, updating live. Each row
   shows the name, tier and model, effort, status (queued, running, done, failed or cancelled),
   elapsed time, tokens and cost, and a **Stop** button while it runs. Click a row to see its
   brief, its result (or error) and its worktree path. The tab's badge counts the ones running.
3. **Gallery** — the session's whole gallery as a grid of thumbnails, with the screenshot box
   (see [Gallery](#gallery)). The tab shows how many items there are.

**Side panel**, per session, in this order. Until you show or hide it yourself, it's open in
windows at least 1200 px wide and closed in narrower ones:

1. **Environment** — where it runs (Local), folder, model and effort, account profile per provider,
   mode, and the session's harness (read-only: new sessions run Claude Code; older sessions keep
   the harness they were made with).
2. **Context** — tokens by system, tools, skills, messages and attachments, as a share of the
   window, plus this session's cost per model. **Compact** summarizes older turns with
   `claude.fast` at low effort (the last 3 turns, or inside one long turn the last 4 tool
   exchanges, stay as they are); the originals stay in history. The summarizer sees the start
   of the conversation (the goal) and its end when the middle is too long. The card warns at 70%
   and 90% full. Before each model call the main agent estimates how full the request is
   (calibrated by the last real request) and at 80% compacts by itself; if it still doesn't
   fit, the oldest tool output is left out of that request with a note. A provider "prompt too
   long" error or a reply cut off by the window compacts and retries once.
3. **Connectors** — MCP servers and skills for this session: the skills it uses, each with a
   remove button, and **Add skill…** with a filter. MCP servers are checkboxes; with more than
   six, the card lists the ones that are on and offers **Add server…** the same way.
4. **Shared tools** — let the session use MCP servers from other machines. This is off by
   default, every job asks first, and it can only be changed while the session is idle.
5. **Outputs** — what this session produced, with a link to the Artifacts page.
6. **Changes** — changed files (git diff in a repo, including subagent worktrees; snapshots
   otherwise), +/− counts, side-by-side diff and per-file revert. Files over 5 MB aren't
   snapshotted: they're listed as "too large to snapshot", without diff or revert. Each subagent worktree has
   **Discard worktree** (removes it and its `gdw/<unit>` branch; asks again, saying what
   would be lost, when it holds work that isn't merged).
7. **Background tasks** — subagents, commands, Codex CLI runs and ElevenLabs jobs with a log
   tail and cancel.

### Gallery

The **Gallery** tab sits at the top of the session, next to **Chat**, **Subagents** and **Prefabs**. It shows,
as a grid newest first: media the session generated (from the agent, its tools and commands that announce
`ARTIFACT:` / `TRAILER_OUTPUT:` lines), your own uploads, and every image, video and audio file in the project's
capture folders (`Logs/harness/screenshots`, `Logs/harness/replay`, `Recordings`, `Screenshots`, `Captures`,
`Assets/Screenshots`) and in folders you import with **Import folder…** (up to 20 per session; remove one with its ×).
Folder files are served only by id from those folders, never by a free path. The chips filter to **Generated**,
**Screenshots & folders** or **Your uploads**; **Refresh** rescans the folders (they are also rescanned when the window
regains focus). Click an image or a video to open it larger, with its prompt, how it was captured and **Open in
Finder**. Videos and audio show a play badge. The agent lists the same entries with its `gallery` tool.

Images a tool generates (ComfyPlug, screenshots, MCP tools) also appear in the **Chat** itself, inline
at the tool call that made them. A reply (everything the agent does between two of your messages) that
produced images ends with a row of small thumbnails of all its images, in order. Click an inline image or a
thumbnail to open the same preview; with several images, Left / Right (or the arrows) step through them and
Escape closes it.

**Take a screenshot.** Type what the picture should show in the box ("player at the cave entrance,
night, low angle") and press **Take screenshot** (or Enter). A spinner card appears right away and says
whether the shot is still being framed or has been captured. Behind it, a short side agent
(`[unity] screenshot_tier`, Sonnet by default, effort low, `screenshot_max_turns` = 12 turns) finds the
subject, frames the shot and captures it. It only has the read-only file tools, a scene-file reader and a
screenshot-only Unity tool. It never edits project source files or saves a scene, and it can't move anything in your
scene. Captures use a temporary camera that is removed again, or render an existing camera as it is.
If it started Play Mode, the app attempts to stop it afterwards; exiting Play Mode is best effort.
Approval depends on the route: MCP uses an **MCP tool** card; live captures with framing use an
**eval** card showing the temporary-camera code; batch and plain live captures use a **Unity screenshot**
card with **Always allow `screenshot` in this project**. Plan only mode refuses screenshots, including
further captures and play calls if you switch modes during a request. Screenshots only write into
`<project>/Logs/harness/screenshots/` (Unity's default `.gitignore` already ignores `Logs/`), and the
gallery entry keeps your prompt as its caption, the route and the camera it used. A failed capture shows its reason
(hover for the full text) with the fix it needs, for example **Install harness scripts** when a batch capture needs
the headless-ops editor scripts, and a **Retry** button.

How each route captures:

| Route | Capture |
|---|---|
| MCP for Unity | Requires `manage_camera`: `action=screenshot` (Game view), a named camera or a temporary camera at a position and rotation (or aimed at an object) that the tool removes again. Uses the MCP tool approval card |
| Unity CLI, live Editor | the Pipeline `screenshot` command (the Game view as it is); with framing, an `eval` of a fixed snippet that renders a hidden temporary camera and destroys it (the eval card shows the code) |
| Unity CLI batch / unity.sh (Editor closed) | `unity.sh screenshot` → `HarnessCli.Screenshot` (harness scripts version 3): opens the scene without saving it, renders a temporary camera (or a named one) to a PNG, exits. Always with a graphics device, never `-nographics` |

**Batch limits.** With the Editor closed the agent can't look at the scene. It reads the saved `.unity`
file instead (cameras, lights and objects with their world positions) and picks an existing camera or a
position plus a look-at target from it. So only saved changes are in the picture. Lighting and time of
day aren't changed (the request's time of day is recorded, not applied). The default scene is the first
enabled scene in the build list. Text serialization (Unity's default) is needed to read the scene. Older
harness scripts (version 2) have no screenshot entry point: the entry fails with **Install harness editor
scripts** as the fix. With the Editor open but no live route, the shot runs on a copy of the project
when `clone_when_open` isn't `"never"` (unsaved changes not included); otherwise the entry fails with
the reason and the chip's actions (install the Pipeline package, close the Editor).

**Terminal** (⌘J). Shell tabs run your login zsh in the session folder. Agent commands stream
into their own read-only tabs.

**Artifacts.** Switch between All, Claude, OpenAI and ElevenLabs. The tabs are Artifacts (with
version history), Media, Files and Links, grouped by session. You can open each item (HTML
renders in a sandboxed frame), jump to its message, download it, reveal it in Finder, copy its
path, send it to the chat or a subagent, mark it sensitive or delete it. Copying to Downloads never
overwrites: a second copy becomes `name (2).ext`. **⌘K** searches titles, file names, links,
transcripts and the text of PDFs and Word, PowerPoint and Excel files. You can scope a search to
the current tab, all chats or selected chats, and filter it by kind, provider, model, source and date.
A subagent reads what you send only while it runs. Pick a finished one (or a Codex CLI run,
which takes no messages) and the app says so and offers to **Run a follow-up** (it asks the
orchestrator: it posts "Follow up on subagent … with item …" to that session and starts the main
agent) or to **Send to chat** (the session's composer) instead.

**ElevenLabs.** This page has:

- a quota bar
- text to speech, with voice previews, sliders and a character and credit estimate
- speech to text, with upload or record, speaker labels and a click-to-seek transcript
- sound effects and music, with variations
- voice changer
- voices: your own and the shared library, with favorites
- history of every generation

Sections your plan can't use are hidden. Voice design and cloning link to ElevenLabs' own
consent and verification flow.

The agent's `music` tool takes either a prompt with a length or a **composition plan**: sections
(`{"chunks": [{"text": "[Build] rising synths", "duration_ms": 25000, "positive_styles": [...],
"negative_styles": [...]}]}`, 3–120 s each, 10 minutes in total) whose lengths `music_v2_5` keeps exactly, plus an
optional `seed`. The trailer maker uses it to cut music to a beat sheet. The confirm card estimates music at about
1,500 credits per minute of summed section length. Rough budget for a 60 s trailer: about 1 minute of music (plus
an alternate or two), a few VO lines, and around 10 sound effects at about 40 credits per second.

**Tasks.** The Kanban task board you and the agent share; see [Task board](#task-board).

**Schedule.** Scheduled prompts (cron or presets); this page was called Tasks before the task
board arrived. Each run starts a new session with its own
model, effort, folder and mode. Schedules only fire while the app is running. Cron lines use
standard weekday numbers (0 and 7 are Sunday, `1-5` is Monday to Friday) and day names
(`mon-fri`); custom lines also accept `once:2026-12-01T09:00` and `every:30m`.

**Skills & MCP.** Enable skills globally, use one in chat, view or edit `SKILL.md`, and create
new skills (see [Built-in skills](#built-in-skills)). The editor (Monaco, loaded on first use)
checks the frontmatter as you type: YAML errors, a `name` that is lowercase letters, digits and
dashes and matches the skill's folder, and a `description` of at most 1024 characters. **⌘S**
saves, and closing or reloading with unsaved changes asks first. The skill's other files
(`references/`, `scripts/`, `templates/`) are listed beside it. Built-in skills open read-only;
**Customize** copies the skill with its files to your skills folder, where your copy takes
precedence and can be edited. Add or edit
MCP servers (stdio command or HTTP URL), test them, see their tools and set defaults. Env vars
and headers whose names look secret (`*KEY*`, `*TOKEN*`, `*SECRET*`, `*PASSWORD*`, `*_PAT`,
`*AUTH*` such as `Authorization`) are stored in the Keychain (service `GameDevWorkstation`, account
`mcp:<server>:<NAME>`, headers `mcp:<server>:header:<Name>`), not in SQLite. The page shows them as
`••••last4`; leave that as is when editing to keep the value, or type a new one. Removing a server
deletes its entries, and rows saved by older versions are moved to the Keychain at startup. With
`GDW_NO_KEYCHAIN=1` (development) they stay in SQLite and the log warns.

Built-in servers (`[mcp.presets.*]` in config; today `unity`, MCP for Unity) are added once at
startup, off by default for sessions, and carry a **Built-in** badge with a note on what they need.
If their command isn't installed the row says how to fix it. Edit one and **Reset to default**
puts it back; remove one and it isn't added again (Reset via `POST /api/mcp/servers/<name>/reset`
restores it). A server of yours that already has a preset's name is never touched.

The skills list has a filter field, and long descriptions show two lines with **More**. Each
section starts with an assistant box. Describe what you need ("a skill that turns meeting
notes into action items", "tools to query my Postgres database"), press **Find or create**
(skills) or **Find and add** (MCP), and a small agent (`[assistant]` in config: Haiku 5.5 at
high effort, 20 turns, $0.50 cap per request) does one of three things:

- installs an existing one from a trusted source. A URL you give, or an official or well-known
  repo. GitHub blob/tree links work. It fetches `SKILL.md` and the files it links to in the
  same folder, size-capped.
- searches the web for one (`web_search` / `web_fetch`) and installs the best match.
- writes a new skill with valid frontmatter. For MCP it never invents packages: it says when
  nothing trustworthy exists.

Its steps show live in the box, and you can cancel it there or under Background tasks. When
it finishes, the box shows a short summary with buttons to open the new skill or server. Rules
the backend enforces:

- It never replaces an existing skill or server unless your request names it.
- Adding an MCP server always shows an approval card in the box first, with the exact command
  or URL. It prefers `npx -y <package>` and `uvx <package>`.
- Installing a skill from a URL shows an approval card first, with the source URL, the first 200
  lines of its `SKILL.md` and the linked files it would save. Declining saves nothing. A skill the
  assistant writes itself gets the same card (it may have read web pages while writing it); its
  subject is `written by the assistant: <name>`, so only `skill_install:*` skips it.
- It never stores secrets. Env vars that look like keys or tokens are refused, and it tells you
  which variable to add yourself.
- Its usage shows in My usage under role `assistant` (feature `skill_assistant` /
  `mcp_assistant`), not under any session.

**My usage.**

- A status strip shows Online / Auth failed / Unreachable for each provider and profile. It
  checks at launch, every 15 minutes, and when you press Refresh.
- Each model gets a card: tokens over time, cost, latency p50/p95, error and rate-limit rates,
  cache hit rate, effort mix, context fill, main vs subagent share, top sessions and rate-limit
  headroom.
- An ElevenLabs card shows credits by day, feature and voice.
- A comparison table includes success rates from `delegation_stats`.
- Delegation savings compare actual cost with an estimate of the cost if the orchestrator had
  done everything at its own prices.
- Export to CSV.

**First run.** Until you've added an Anthropic key, picked a folder for a session and tried a
skill, the empty chat shows a short **Getting started** checklist (OpenAI and ElevenLabs keys are
optional steps) with buttons to each place. It disappears once done, or for good with its ×. A
message sent without a key gets a plain "add your key" note with a button to Settings → Accounts.

**Settings.** Accounts, models and effort, delegation budgets, modes and allowlist, data policy,
ElevenLabs defaults, Appearance and Storage. **Storage** shows the database (and its event log
and file snapshots), media, subagent transcripts and logs with their sizes, and **Compact database
now** (prunes old events and runs `VACUUM`). Every day, and at startup, the app deletes events
older than `event_retention_days` and gives free pages back (`PRAGMA incremental_vacuum`; new
databases use incremental auto-vacuum, older ones switch at the first Compact). The event log only
replays what a window missed during a short disconnect; a window that was away longer reloads.
Appearance sets a background image, GIF or video per theme,
with fit, dim, blur and panel opacity. Video pauses when the window is hidden or on battery
under 20%, and shows a still frame when Reduce motion is on.

## Task board

The **Tasks** page (Kanban icon in the sidebar footer) is a board you and the agent both work
on. The database starts with one board, **Game**, with the columns Backlog, To do, In progress,
Review and Done; Done is a *done column* (its tasks count as finished and searches leave them out
unless asked). Add, rename, reorder (Move left / right in a column's … menu) and delete columns,
mark any column as a done column, and add, rename, switch and delete boards from the board menu
next to the title. Deleting a column moves its tasks to another column of the board; deleting a
board deletes its tasks too and asks first, and the last board can't be deleted.

**Codes.** Every task gets a code from one global counter: `Task00001`, `Task00002`, … (five
digits, more after `Task99999`). A number is taken inside a database write transaction, so two
windows or the agent creating tasks at the same time never get the same one, and it is never
handed out again, even after the task is deleted for good. Everywhere a task is named (the
filter bar, `/task`, the agent tools, the REST API) the code works in any case, or as the bare
number: `Task00012`, `task12`, `#12`, `00012` and `12` are the same task.

**Cards** show the code, title, priority, labels, the due date (red once it's overdue and the
task isn't in a done column), subtask progress, comment count and assignees' initials ("Me" is
you, the robot is the agent). A small robot next to the code marks tasks the agent created or
changed. Drag cards between and within columns, or use **Add task** at the bottom of a column. The
filter bar narrows the board by text or code, assignee (or Unassigned), label, priority and due
date (overdue, today, within 7 days, no date).

**Task drawer.** Click a card to edit everything: title, board and column, priority, due date,
labels, assignees (any name; "me" and "agent" are special), the Markdown description, subtasks
with their own checklists (tick, rename with a double-click, reorder, remove), the sessions
linked to it (click one to open it), comments (the agent's are marked), and the history of the
last 30 changes. **Archive** moves a task to **Recently deleted** (header button), where it can be
restored to its column or deleted for good. Changes from the agent or another window appear at
once (`task.*` events on the live connection).

**`/task` in the composer** (with autocomplete for subcommands, codes and column names):

| Command | What it does |
|---|---|
| `/task new <title> #label !high @column` | Create a task; `#label` (repeatable), `!none\|low\|medium\|high\|urgent` and `@column` are optional (`@in-progress` for names with spaces) |
| `/task <code>` | Put the task into this conversation (a collapsed "Task attached" row with its fields, description, subtasks and last comments) and link the session to it |
| `/task move <code> <column>` | Move it to a column of its board |
| `/task done <code>` | Move it to its board's done column |
| `/task list [words]` | Open the Tasks page filtered by the words |
| `/task link <code>` | Link this session to the task |
| `/task` | Open the Tasks page |

**The agent** has the tools `task_boards`, `task_search`, `task_get`, `task_create`,
`task_update` (fields, moving between columns and boards with `position` top or bottom,
assignees replace / add / remove, and subtask and checklist ops `add rename toggle move remove
add_item rename_item toggle_item move_item remove_item`, applied all or nothing), `task_comment`,
`task_archive` and `task_restore`. Its results always name tasks by code. A task it creates is
linked to its session. One line in the system prompt tells it the board exists and to refer to
tasks by code, so "what's left on Task00012?" works. In Plan only mode the board is read-only for
the agent; subagents can be given the three read tools, never the others. A session can turn the
tools off with the setting `task_board = false`.

**REST** (next to the scheduled tasks, which keep `/api/tasks` and `/api/tasks/{id}`):

| Endpoint | |
|---|---|
| `GET /api/tasks/boards` | boards with columns and task counts, people, priorities |
| `POST /api/tasks/boards`, `PATCH/DELETE /api/tasks/boards/{id}` (`?force=true`) | boards |
| `POST /api/tasks/boards/{id}/columns`, `POST /api/tasks/boards/{id}/order`, `PATCH/DELETE /api/tasks/columns/{id}` (`?move_to=`) | columns |
| `GET /api/tasks/search?q=&assignee=&label=&priority=&due=&board=&column=&include_done=&archived=` | search |
| `GET /api/tasks/archived`, `GET /api/tasks/suggest?q=`, `GET /api/tasks/by-session/{id}` | Recently deleted, code autocomplete, a session's tasks |
| `POST /api/tasks/items`, `GET/PATCH/DELETE /api/tasks/items/{code}`, `GET /api/tasks/by-code/{code}` | tasks (`DELETE` only from Recently deleted) |
| `POST /api/tasks/items/{code}/subtasks` `{ops}`, `/comments`, `/done`, `/archive`, `/restore`, `/sessions`, `/attach`; `DELETE …/sessions/{id}` | the rest |

The tables (migration 4) are `task_boards`, `task_columns`, `board_tasks`, `task_counter`,
`task_subtasks`, `task_checklist`, `task_comments`, `task_activity` and `task_sessions`.

## Campaigns and workflows

Campaigns and workflows run on the built-in loop with an API key. Workflows aren't available
in Claude subscription sessions, including sessions from the new-session screen.

Two ways to run work in phases whose checks the app evaluates itself (an agent saying "done"
never counts):

- A **workflow** (a *chain*) runs in one session: its steps advance in place and its state lives
  in the database.
- A **campaign** spans several sessions. Its state is also a Markdown file in the project,
  `.gamedevworkstation/campaigns/<slug>.md` (request, design target, scope, constraints, phases, coverage,
  feature ledger, decision log, discoveries, review queue, active context, continuation state,
  completion), which you can read and edit; the app owns the Phases, Coverage, Feature ledger and
  Continuation sections and keeps your own sections where they are.

**Templates.** Both are built from workflow templates, TOML files in a skill's `chains/` folder
(the format is in `backend/gamedevworkstation/features/chains.py`). The Unity pack ships eight, offered in
Unity projects:

| Template | Runs as | Phases |
|---|---|---|
| `new-mechanic` New mechanic | chain, campaign | Spec → backlog story → code → compile → behaviour tests → play-verify → commit |
| `bugfix` Bug fix | chain, campaign | Reproduce with a failing test → fix → the repro test and the suite pass → commit |
| `juice-pass` Juice pass | chain, campaign | Baseline screenshots → game-feel pass → before/after play evidence → design critique → commit |
| `content-batch` Content batch | chain, campaign | Plan the items → produce them (Fleet-eligible: one unit per `Assets/Game/<Kind>/<Item>/`) → wire → verify |
| `perf-pass` Performance pass | chain, campaign | Baseline perf report → fix loop (no new anti-patterns) → compare |
| `release` Release | chain, campaign | Freeze → full tests → build → headless smoke → spec-audit critique → changelog and tag |
| `replace-system` Replace a system | chain, campaign | Build beside → parity verify → switch → remove the old system |
| `milestone` Milestone | campaign | One phase per story of the current milestone (from `BACKLOG.md`), then the milestone exit |

User skills can ship their own templates. An invalid file is left out and listed with its errors
(`GET /api/chains`). A phase's `done_when` conditions are `file_exists`, `command_passes` (a
script's `RESULT:` line, e.g. `asset_audit`), `metric_threshold` (`[VERIFY]`/`[PERF]` values),
`gate` (a quality-ladder level of the stories in scope, or a hook gate by name), `visual_verify`
(a fresh screenshot), `git_clean` and `manual` (you answer Pass or Fail on a card); every phase
needs at least one the app can check.

**Starting a workflow.** In a built-in loop session with an API key, type `/workflow <id> <what to do>` in the composer, or `/workflow <id>`
to attach it as a chip and type the request next; the skills button lists the folder's
**Workflows** first. Sending starts the chain in this session. The agent finishes each step with a
`---HANDOFF---` block (What / Decisions / Unresolved / Reversibility) and `chain_step_done`; the
app checks the step, and a failure costs one of its retries (3 by default). When none are left the
chain is **parked** and waits for you.

**Starting a campaign.** On the **Campaigns** page, **New campaign**: template, project folder, the
request (a request under about 20 words is better as a workflow), budget, autopilot, model, effort
(high or below) and mode. **Start** opens the planning session: the agent fills the design target
(end states, never "improve X"), scope (`BACKLOG.md` stories, claimed paths, out of scope) and
constraints, and calls `campaign_submit_plan`. A read-only validator maps your request to the
plan; gaps and "delta" targets go back to the agent (twice at most), then the **Approve plan** card
appears (Approve / Revise / Park, with notes). Each phase then runs in a new session in the
campaign's sidebar group, starting with a brief the app assembles from the campaign file. At
the start of every phase the app records a checkpoint ref
(`refs/gamedevworkstation/checkpoints/<slug>/p<N>`); it never resets your tree, and the page shows the
`git restore` command for you to run.

**Autopilot** continues a running campaign or workflow after each turn while nothing waits for you,
the turn didn't fail, spend is under the budget, there was progress (changed files, new evidence,
a log entry) and the agent didn't end on a question. It pauses after `max_auto_turns` turns in a
phase or `stall_turns` turns without progress, and moves to a new session before the context gets
too large (`on_cost`). **Breakers** park a run: retries used up, compile errors up by 5 in a
phase, a test that passed earlier in the campaign now failing, two failed drift checks (a cheap
check every two phases that the work still serves the request), the budget or session limit.

**On the page** each run shows its status, phase, spend, the current phase's checks and Next
action, with **Start**, **Approve plan**, **Revise plan…**, **Pause**, **Resume** (claims the run
for its session; only one session works on a campaign at a time), **Park**, **New session**
(continue the phase in a fresh session), **Abandon**, the session chain and the checkpoints. The footer has cost and time per story,
the first-pass gate rate, retries per phase, escalations and parks by reason. A session that runs
a campaign or workflow has a **Campaign** card in its side panel with the same essentials. When a
run is parked, waits for you, is paused by the app (for example, the next phase is ready in a new
session with autopilot off) or is done, a notice appears on whatever page you're on, with
**Open**.

**Fleet phases.** A phase marked `fleet = true` (Produce in Content batch) gets a Fleet section in
its brief: when the work splits by folder, the agent runs it as a wave (`run_wave` with the
campaign's id, then `wave_status`, `merge_wave`, `close_wave`). Each unit's discoveries go to the
campaign file's Discoveries (marked `fleet:<unit>`) and to `.gamedevworkstation/discoveries/<date>.jsonl`.
Without a git repository, or with `[fleet] enabled = false`, the brief says so and the phase runs
in the session.

**Blocking gates.** A template's `blocking_gates` make those hook gates block in its sessions even
where the gate is advisory: Performance pass and Release make `unity.antipatterns` (new
anti-patterns in changed scripts) block finishing a turn, with the usual fix attempts. Elsewhere it
stays advisory.

**Tasks.** Task codes in a campaign's or workflow's request (`Task00012`) link every session of the
run to those tasks on the task board.

**Harness.** Campaigns and workflows use the built-in loop with an API key (their tools, autopilot
and gates live there). Workflows aren't available in Claude subscription sessions: the Tools menu
hides them and `/workflow` explains why. New sessions from the new-session screen use the Claude
subscription. A session's harness can't change while a campaign or workflow runs.

**The agent's tools** (only in campaign or workflow sessions; the `campaign` skill is pinned
there): `campaign_status`, `campaign_log` (decision, discovery or note), `campaign_pause` (with an
optional question for the review queue), `campaign_submit_plan` and `campaign_phase_done`
(campaigns), `chain_step_done` (workflows).

**REST:** `GET /api/chains?folder=&kind=`, `GET/POST /api/campaigns`,
`GET/PATCH /api/campaigns/{id}`, and `POST /api/campaigns/{id}/{start|pause|resume|park|abandon|`
`approve_plan|revise_plan|rollover|check|review}`. Events: `campaign.updated`, `campaign.paused`,
`campaign.done`. The tables (migration 3) are `campaigns`, `campaign_sessions`, `gate_runs`,
`fleet_waves` and `fleet_units`.

## Sessions

**The list.** The sidebar shows **Pinned** sessions first, then your **groups**, then the rest
under **Sessions**. Groups have a name, a color and a count. They fold open and closed, and the app
remembers which are folded. The list button next to **+** (top of the sidebar) has:

- **New group**
- **Group by**: Groups (default), Folder (the session's working folder), Date (Today / Yesterday /
  Previous 7 days / Older) or None
- **Sort by**: Last activity (default), Created or Name
- **Archived** and **Trash**

The app remembers these choices in this browser profile (`localStorage`).

**Each row** shows the title and the time of the last activity, plus any of these:

- a spinner while the agent works
- a hand when an approval card is waiting for you
- a solid dot and bold title for a reply you haven't seen
- a warning triangle when the last turn failed

Hover a row, or move the keyboard focus to it, for its **…** button, which opens the same menu
as a right-click (Tab reaches it from the focused row).

**New session (+ or ⌘N)** opens the new-session screen; the session is made when you send its
first message, so no empty "New session" rows pile up. It joins the current session's group (or the
group whose **+** you pressed).

**The new-session screen** asks *What should we work on, <your first name and last initial>?* (the
Mac account's full name; never your Claude login or email). Below it, a card holds the editor and
the new session's settings:

- **Location**: **Chat only** (no folder: Claude Code works in a private scratch folder,
  `<data>/claude_code/<session>/work`, deleted with the session) or **Folder** (Claude Code reads,
  edits and runs commands in that project folder). The folder chip opens the folder picker; your
  recent session folders are the pills under the card, and a click picks one.
- **Model** (Claude models, with their tiers), **effort**, and **mode**: Plan only, Ask before
  edits, Accept edits or Auto ("Claude decides what's safe; risky actions are refused or asked").
  There is no bypass-permissions mode.
- **Tools** picks a skill for the first message; `/` commands work as in the chat (`/model`,
  `/effort` and `/mode` change the card; `/task new` makes a board card).
- **Send** (Enter) creates the session and sends the message.

Every new session from this screen runs **Claude Code on your Claude subscription** (harness `claude_code`, the
`[sessions].default_harness`); there's no harness choice. Sessions made before keep their harness,
shown read-only in the Environment card. If the `claude` CLI is missing or logged out, the screen
shows a slim notice (*Claude Code isn't logged in: run `claude auth login`*) with Copy and Retry.
The paperclip (or drop/paste onto the card) attaches files to the first message, as in any session.

**The session menu** has:

- **Open artifacts**
- **Rename**: inline. You can also double-click the row, press F2, or press Enter on a focused row.
- **Regenerate title**
- **Pin / Unpin**
- **Move to group ▸**: your groups, **New group…** or **Remove from group**
- **Duplicate**: copies the settings and every message
- **Archive / Unarchive**
- **Mark as unread / read**
- **Reveal folder in Finder**: only when the session has a folder
- **Export as Markdown**
- **Delete**: moves the session to Trash. The toast has **Undo**.

**Groups.** Make one with **New group**: from the list button, or from *Move to group ▸ New
group…*, which also moves the session there. Then type its name. A group's **…** button (or
right-click) has these actions:

- New session in group
- Rename (or double-click the name)
- Color
- Collapse / Expand
- Delete group: its sessions become ungrouped; none are deleted

**⌘N** in a grouped session puts the new session in the same group.

**Drag and drop:**

- Drag sessions onto a group to move them there. Drop them on **Sessions** to remove them from
  their group, or on **Pinned** to pin them.
- Drag a group's header to reorder the groups.
- Drag pinned sessions to reorder them.

**Selecting several.** ⌘-click adds or removes a session; ⇧-click selects a range. A bar appears
at the bottom with Pin, Move to group, Archive, Delete and Clear (Esc also clears). Right-clicking
a selected row opens the same bulk actions.

**Archived and Trash.** These views are at the bottom of the sidebar. Archived sessions leave the
main list but stay searchable. Sending a message to one brings it back. **Trash** rows offer
**Restore** and **Delete forever**, and there is **Empty trash**. Deleting a session first stops
its run, its background jobs and its approval cards. Deleting it for good also removes its events,
file snapshots, jobs, approval cards, indexed items and the files the app stored for them (unless
another session still uses a file), its subagent transcripts and its worktrees; usage records stay
for My usage. Sessions stay in Trash for 30 days
(`[sessions] trash_days`); the app empties older ones at startup and once a day.

**Search.** The search box matches titles as you type. A moment later, matches in message text
appear under **In messages**, with a snippet. Click one to open the session at that message;
Enter opens the first result. Message search uses an FTS5 index that triggers keep up to date.

**Fork.** Hover any message in the chat and press **Fork**. You get a new session with the
conversation up to and including that message, and it opens. A forked session starts with a
**Forked from …** link back to the original. Forks and duplicates don't copy a harness's resume
id (the Agent SDK session or Codex thread). The copy starts its own.

**Unread.** A session becomes unread when a reply arrives while you aren't looking at it: another
session is open, or the window is hidden. Scheduled task runs count too. Opening the session marks
it read.

**Auto-titles.** After the first reply, a session still named after your first message gets a
3–6 word title. It's written by `claude.fast` at low effort, through the normal provider adapter,
so effort checks and spend limits apply. Its usage shows in My usage with role `title`. It never
delays or fails a turn; without a key, or if the call fails, the title stays as it was. Renaming a
session yourself turns this off for that session. *Regenerate title* asks again at any time. Turn
it off with `[sessions] auto_title = false`.

**API.** Everything above is plain REST, and each change is published as an event
(`session.created` / `session.updated` / `session.deleted` / `groups.updated`), so other windows
stay in sync:

| Route | What |
|---|---|
| `GET /api/sessions?view=active\|archived\|trash\|all` | list (default: active) |
| `PATCH /api/sessions/{id}` | also `group_id`, `archived`, `sort_order` |
| `DELETE /api/sessions/{id}` / `?purge=1` | move to Trash / delete for good |
| `POST /api/sessions/{id}/restore`, `POST /api/trash/empty` | Trash |
| `POST /api/sessions/bulk` `{ids, action, group_id?}` | `pin unpin archive unarchive delete restore purge move read unread` |
| `POST /api/sessions/reorder` `{ids}` | order of pinned sessions |
| `POST /api/sessions/{id}/duplicate`, `/fork` `{message_id}` | copies |
| `POST /api/sessions/{id}/read`, `/unread`, `/title` | read state, regenerate title |
| `GET /api/sessions/search?q=` | title and message matches; snippets mark matches with `\x02`…`\x03` |
| `GET/POST /api/groups`, `PATCH/DELETE /api/groups/{id}`, `POST /api/groups/reorder` | groups |

## Claude Code sessions

Checked against claude 2.1.308 logged in with a claude.ai (Max) subscription; the redacted captures
are in `tests/fixtures/claude_stream/` and the test CLI replays them. A later Claude Code release can
change these details: see Troubleshooting.

**What it is.** A session on the **Claude Code (subscription)** harness runs your own `claude` CLI
(Claude Code, installed by you and never modified or bundled) inside GameDevWorkstation. You chat
in the normal chat; Claude Code's own loop and tools do the work in the session folder (a worktree
folder works too: the CLI runs there), and its replies, tool cards, approvals and usage show up like
any other session. Every new session from the new-session screen uses it (see
[the new-session screen](#sessions)); older sessions keep their harness. A chat-only session (no
folder) runs in a private scratch folder, `<data>/claude_code/<session>/work`: the CLI's working
directory and the folder scope of its approvals, removed when the session is deleted for good.
Older chat-only sessions keep `<data>/sessions/<session>` so Claude can find their transcripts
when resuming.

**The chat box.** A Claude Code session keeps the new-session screen's card after it starts: the
paperclip, *Chat only* or the folder (fixed once the session has started; click the folder to show it in
Finder), the model (Claude models by name), effort, permission mode (Plan only, Ask before edits,
Accept edits, Auto), Tools and Send. Changing a dropdown updates the session; the next message uses it.

**Session modes (folder sessions).** On the new-session screen, once a folder is chosen, **Modes**
offers two switches. They're set when the session starts.

- **Skipper mode.** After each turn, GameDevWorkstation asks Claude Code for a handoff (goal, what
  was done, current state, decisions, open problems, next step) and saves it as
  `<folder>/.gdw/sessions/<session id>/handoff-001.md`, `handoff-002.md` and so on. It then ends that
  Claude Code conversation and starts a fresh one with the handoff in its instructions, ready for your
  next message. Every prompt starts with a clean context; the chat stays one thread, and a note marks
  each handoff.
- **Central doc.** After each turn, Claude Code is asked for the updated version of one summary doc:
  goal, what's happened, current state, decisions, open questions, next steps. It's saved as
  `<folder>/.gdw/sessions/<session id>/central.md`. With Skipper mode on too, the central doc is the
  handoff, so each turn takes one extra step, not two.

Both extra steps are text-only (tools are refused during them), don't appear as chat messages, and
count toward your usage like any other turn. Add `.gdw/` to the project's `.gitignore` if you don't
want the docs committed.

**Attachments.** The paperclip works as in other sessions. Attached files go to Claude Code inside the
message itself, the way the API takes them: images (already converted and shrunk at upload) and PDFs
as base64, text files as text, audio as its transcript (when there is one), and other binary files
as a note. Each one comes after a `[Attached image: name]` line. Claude Code doesn't get the file's
path and doesn't need to read anything outside its folder. Up to about 20 MB of attachments (base64)
go in one message; the oldest beyond that are replaced by a note. Files marked sensitive follow your
data policy for Anthropic.

**Your login.** These sessions use the Claude account you logged in to with `claude auth login`.
GameDevWorkstation passes no API key and never uses `--bare`. Every CLI process (including status
probes) receives an env allowlist: `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `LANG`, `LC_*`, `TERM`,
`TMPDIR`, `TZ`, `SSH_AUTH_SOCK`, proxy variables (`HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, `ALL_PROXY`,
any case), `XDG_*`, and `__CF_USER_TEXT_ENCODING`; on Windows also the profile and system variables
`claude` needs to find your login and start (`USERPROFILE`, `HOMEDRIVE`, `HOMEPATH`, `APPDATA`,
`LOCALAPPDATA`, `ProgramData`, `ProgramFiles*`, `SystemRoot`, `SystemDrive`, `windir`, `ComSpec`,
`PATHEXT`, `TEMP`, `TMP`, `USERNAME`, `USERDOMAIN`, `COMPUTERNAME`, `OS`, `PROCESSOR_ARCHITECTURE`,
`NUMBER_OF_PROCESSORS`); plus GDW's `MCP_TOOL_TIMEOUT`. All other variables,
including provider credentials, `GDW_KEY_*`, `GDW_TOKEN` and arbitrary secrets, are excluded.
**GameDevWorkstation never reads, copies or stores your tokens**: it doesn't open `~/.claude` or the
Keychain entry, and it never runs the login for you.

**Logging in.** Run `claude auth login` in a terminal (it opens your browser). Settings → Claude
Code shows the CLI it found, its version and what `claude auth status` says. On Windows the app looks
for `claude` on PATH, then `claude.exe` or `claude.cmd` in `%USERPROFILE%\.local\bin`,
`%USERPROFILE%\.claude\local`, `%APPDATA%\npm` and `%LOCALAPPDATA%\Programs\claude`. The Claude
desktop app's login is separate from the CLI's: log in once with `claude auth login` as well. An
Anthropic API key saved in GameDevWorkstation's Settings is for the built-in harness only and never
reaches `claude`. If a session isn't
logged in, its reply is a card: *Run `claude auth login` in a terminal, then retry*, with **Retry**.
Only the most recent login card offers Retry. If `claude auth status` reports an API key login,
the session warns, records usage with `billing='api'`, and checks the normal spend limits before
each turn; a reached limit refuses the turn. Subscription logins record `billing='subscription'`.

**How resume works.** Each GameDevWorkstation session keeps one `claude -p` process running
(stream-json in and out) with its own Claude Code conversation id. When the process ends (you quit
the app, it crashed, or you changed the model, effort, mode or Claude Code settings), the next
message starts it again with `--resume <id>`, so the conversation carries on. The session header
shows `claude --resume <id>` with a copy button: paste it in a terminal to continue the same
conversation in Claude Code itself. Sessions started this way don't appear in `claude --resume`'s
picker, only by id. If the saved conversation is gone (Claude Code deletes old transcripts, after 30
days by default), the session starts a new one with a short recap. `/clear` starts a new Claude Code
conversation too.

**GameDevWorkstation's tools.** Claude Code gets GameDevWorkstation's own tools as `mcp__gdw__*`
through a small MCP server inside the backend: the task board (`task_*`), `unity`, saved items
(`list_items`, `get_item`, `read_output`), `session_usage` (read-only: this session's tokens and cost,
per model and in total), `read_skill`, gates (`run_gate`), `view_image`,
ElevenLabs, and the MCP servers you turned on for the session in Skills & MCP (MCP for Unity, ...).
They run exactly as in the built-in loop: same approval cards, same Plan only refusals. Tools Claude
Code already has (files, shell, web) and tools that need the built-in loop or an API key
(subagents, waves, campaigns, `critique`, `web_search`) aren't offered. The server only answers on
127.0.0.1, checks the Host and Origin headers, and each claude process gets its own random token (in
a `0600` file in the session's data folder) that only works for that session and stops working when
the process ends (the token is revoked); the MCP config file is then removed. Purging a GDW session removes only its
`data_dir/claude_code/<session-id>/` folder. Your own Claude Code MCP servers and a folder's
`.mcp.json` are excluded by `--strict-mcp-config` unless you turn on Settings → Claude Code →
**Your MCP servers** (`[claude_code].load_user_mcp`); with Settings files **None** your own servers
aren't loaded either. Claude Code loads these tools on demand (its ToolSearch tool), so the first use
of a `mcp__gdw__*` tool in a conversation takes one extra step.

**Approvals and modes.** Every tool call passes GameDevWorkstation's checks first (a `PreToolUse`
hook, on by default: folder scope, sensitive files, git metadata, the before-write snapshot for the Changes card),
then the usual cards for the session's mode (edits in Ask, commands, and permission requests through
`--permission-prompt-tool mcp__gdw__approve`). Questions Claude Code asks you (AskUserQuestion) get a
card with its options, and your pick goes back as its answer. Ask runs Claude Code in `manual`, Accept
edits in `acceptEdits` and Plan only in `plan`; in Plan known file edits and Bash commands are
refused, except the plan file Claude Code writes in its own `~/.claude/plans/` folder (one `.md` file
directly in that folder) before it asks to leave Plan mode. That request (ExitPlanMode) shows
GameDevWorkstation's plan card with the plan text; approving it switches the session to Ask, and
**Keep planning** sends your feedback back. Unrecognized non-GDW tools still get an approval card in Plan mode; the harness cannot classify
their effects. Auto runs Claude Code in its own `auto` mode. Before Claude Code decides, GameDevWorkstation
checks folder scope, sensitive files, git metadata and Plan restrictions, and takes before-write snapshots.
It shows a permission card only when Claude Code asks, and deletes of folders or many files, and git commands that rewrite or discard history (force push, reset --hard, rebase, branch -D …), always ask, even in Auto. So does a script that deletes or moves files (`os.remove`, `shutil.rmtree`, `Path.unlink`, `fs.rmSync`, `File.Delete`, or `rm` run from inside it). A script or heredoc that only edits or writes files doesn't. Quote and glob tricks count as what the shell makes of them (`r''m -rf`, `cat '.en'v`, `cat .en?`), and a delete with a glob (`rm *.cs`, `mv * /tmp`) is a bulk delete. History tools that drop commits (`git gc --prune=now`, `git prune`, `git update-ref`, `git checkout -B` …), remote deletes (`gh repo delete`, `gh api -X DELETE`, `aws s3 sync --delete`) and clipboard text piped into a shell ask too. The fast path that skips the classifier only takes reads inside the project, never of secret files (cloud credentials, Terraform state, service-account keys and the like count as secrets too). GameDevWorkstation never uses `bypassPermissions` or `dontAsk`.
Hook registration failure, timeout or cancellation ends the process with an error; there is no silent
fallback. Auto always requires the hook. In other modes, `pre_tool_hook=false` disables it.

In Auto, Bash commands that pass the same in-project check as the built-in loop (`[modes] auto_fast_path`,
see [Configuration](#configuration)) are allowed by the hook, so read-only commands, simple in-project file writes and Unity compile/test runs
on the project don't wait on Claude Code's own classifier. Anything else (python, `git add`/`commit`, scripts)
still goes to it.

**Hints and Unity steering.** With the hook on, GameDevWorkstation also advises mid-turn. `tool_hints`
(default on) adds a short "load skill X" note when the agent is about to do something a skill covers: a
Unity test run, an `.asmdef` edit, physics code, save files, an art batch, or scene and prefab YAML. Each
skill is hinted once per turn. `unity_steering` (default on) refuses a raw `Unity -batchmode` command on
this project and gives the exact `headless-ops` `unity.sh` command to run instead (it adds the watchdog and
the `RESULT` line). Other Unity commands are allowed.

**What the session is doing.** The chat header shows a badge: **Working** (with "running for N min" while a
long tool call runs), **Waiting for you** (an approval card or a question), **Waiting on background job**
(Claude Code started a background command or Monitor and will carry on by itself) or **Idle**. When Claude Code wakes itself because a background job
finished, the session shows as working again and the turn is recorded like any other. **Stop** also ends
those background jobs. Two settings guard a stuck turn: `tool_watchdog_s` posts one "may be hung, press
Stop" notice when a tool call has made no progress that long (0 = off; it never kills anything), and
`turn_close_grace_s` closes a turn whose final reply arrived but whose result never did, once the CLI has been
completely quiet that long: no events, no open tool, background job or approval (0 = never). A message you send
while Claude Code is finishing work it woke up for is queued, with a notice, and sent once that run has ended;
nothing is written to Claude Code before then. After `implicit_wait_s` (0 = no limit) the run is interrupted.
**Stop** cancels both the run and the queued message.

**Settings isolation.** **Settings files** defaults to **None (your ~/.claude hooks, plugins and
settings files are ignored)**. This passes an empty `--setting-sources=`: no user, project or local
settings, so no custom `CLAUDE.md`, skills, agents, installed plugins or their hooks. Admin-managed
policies still apply; auth, model selection, built-in tools and permissions work normally.
`--safe-mode` isn't used: in Claude Code 2.1.308 it also drops the `--mcp-config` servers, so
GameDevWorkstation's tools and approval cards would be missing (and it still lists your installed
plugins). Selecting a subset of `user,project,local` instead passes `--setting-sources=<list>`.
Startup fails closed if the CLI reports hooks or plugins other than its own built-in ones (even with
explicit setting sources), if it doesn't confirm the PreToolUse hook (`hooks_applied`), or if an MCP
server other than `gdw` appears while **Your MCP servers** is off; missing fields are accepted. If
the session's model isn't in the list of models Claude Code offers your login, the chat says so. GDW explicitly
adds the session folder's `CLAUDE.md`, enabled GDW skills and context pack to the appended system
prompt, capped at 64 KB with a truncation note. CLI stderr and errors redact bearer tokens and API keys.

**Usage.** Each turn records the tokens Claude Code reports for that turn and the increase of its
running cost estimate (which counts the whole conversation, across `--resume`). The cost is Claude
Code's own list-price estimate: for subscription logins, My usage shows it as **Claude subscription
(estimated)**, outside daily and session spend limits. API key logins record API spend and use those
limits. A turn you stop mid-reply reports no tokens. Claude Code reports your plan's usage windows
after each request; when one is used up or close to it, the chat shows when it resets, and when
Claude Code retries a rate limit the chat shows it retrying. These sessions skip the automatic
title (which would call the API): they keep the title taken from your first message.

**Limits.** Stop sends Claude Code an interrupt, which ends the turn and keeps the process; if that
doesn't work, SIGINT (which ends the turn and the process), then the process is killed. Subagents,
delegation, fleet waves, campaigns and workflows need the built-in loop. GameDevWorkstation's
compaction and context meter don't apply (Claude Code compacts by itself). Changes to the system
prompt (mode notes, skills, `CLAUDE.md`) reach a resumed conversation only when it starts anew,
because Claude Code keeps the first one. Messages of Claude Code's own subagents go to the turn's log
in Background tasks, not the chat. Not checked on a live login: an API key login (`billing='api'`
path; only the subscription login was tried), the Opus, Sonnet and Fable model ids in a real turn
(they are in the model list Claude Code reports for a Max login; Haiku 5.5 was used), and `can_use_tool`
control requests (Claude Code sends them only with `--permission-prompt-tool stdio`, which GDW doesn't
use). Those paths are read defensively; see Troubleshooting if a session misbehaves after a Claude
Code update.

**Anthropic's policy.** Anthropic's legal and compliance page for Claude Code allows an end user to
sign in to the unmodified Claude Code binary with their own subscription, while products built for
other people should use API keys, and developers "may not collect, store, or intermediate Claude.ai
credentials or session tokens". Plan limits assume ordinary, individual use. GameDevWorkstation
keeps to that: it is a personal app on your own Mac, it launches only your installed `claude`, it
never touches your credentials, and you drive one turn at a time. Don't share these sessions with
other people or use them for automated bulk work, and re-read that page
(code.claude.com/docs/en/legal-and-compliance) before using it any other way.

## Prompt improver

A request in a Unity session can be too vague to build ("make jumping better"). The prompt improver
looks at your project first, and only when a choice would materially change the work does it ask. It is
on by default and works in built-in and Claude Code sessions. The original message is stored unchanged;
the answers and a task summary are added to the request the model sees for that turn only.

**What it researches** (bounded, read-only, no Editor launch): Unity version, installed packages and the
*active* render pipeline, input handler (old, new or both), scenes in Build Settings, likely candidate
scenes/prefabs/scripts, git state, project docs (GDD, TASTE, BACKLOG), the attached task, any running
campaign and recent console errors. Anything it can't find is recorded as `unknown`, never guessed.
Facts that rarely change are cached and refreshed when the underlying files change.

**What it skips** (the message goes through untouched):

| Case | Reason code |
|---|---|
| Message starts with `*` (the `*` is removed before the model sees it; the transcript keeps it) | `star_prefix` |
| Starts with `/` (including `/task`, `/workflow`, `/skill`) | `slash_prefix` |
| Starts with `#` | `hash_prefix` |
| Scheduled, campaign, fleet and subagent messages, loaded skills, tool results, recaps, handoffs | `scheduled`, `campaign`, `fleet`, `subagent`, ... |
| Chat-only session or a folder that is not a Unity project | `chat_only`, `not_unity` |
| Harnesses other than built-in and Claude Code, or a switch turned off | `unsupported_harness`, `harness_disabled` |
| Turned off in Settings, or an empty message | `disabled`, `empty` |

**Questions.** At most 3 per message, one approval card each, 2-4 options with a recommended one, plus
a free-text box and **Skip (assume)**. A skipped optional question becomes an explicit assumption on the
card (flagged as critical for `target` and `multiplayer`); a skip never stops the turn, only closing a card unanswered does. Topics: `target` (which scene/prefab), `platform_input`,
`acceptance`, `feel` (jump height, apex time, coyote time, hit-stop), `assets`, `performance`,
`multiplayer` (who owns the state) and `bug_replay` (recorded input sequence, scene, seed, checkpoint).
Options come from your own project facts; it never assumes permission to buy or download assets.
If your message says not to ask ("don't ask me questions", "make sensible choices", "use your
judgment", "I'm away"), it asks nothing: the choices it would have asked about become assumptions on the
task card, each with the recommended option. "Ask me before ..." in the same message wins.

**Evaluation output and skills.** In Claude Code sessions the evaluation comes back as structured output
(the helper is started with a JSON schema); where that isn't available it is parsed from text, with one
repair call as the fallback. For routing, the model sees a menu of skills with each skill's "Use when"
text, general-purpose skills last, trimmed to fit a size cap.

**Task card.** Every run saves an indexed draft with the goal, scope, acceptance criteria (each with a
verification type and a target where numeric), a quality ladder level (L1-L4 or manual), effort and
budget recommendations, your answers, assumptions, risks and a routing suggestion (skills, MCP or CLI,
harness). It is a recommendation only: it never spends money or switches harness. **Save to Tasks** on the
card writes it to the Backlog. A Backlog task is created automatically only when you answered at least
one question; for an explicitly attached task a proposal comment is added and its text is never
overwritten. In Plan only mode, or with the task-board tools off, only the draft is kept.

**Settings** (`[prompt_improver]`, Settings > Prompt improver, changes apply to the next unsent turn):

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | master switch |
| `builtin_enabled`, `claude_code_enabled` | `true`, `true` | per harness |
| `max_questions` | `3` | 1-3 |
| `model` | `claude.fast` | alias; Claude Code accepts only a model your login lists, no silent fallback |
| `effort` | `low` | `none`, `low`, `medium` or `high` (above high is refused) |
| `max_calls` | `2` | 1-2: one evaluation plus at most one synthesis |
| `max_input_tokens`, `max_output_tokens` | `4096`, `2048` | per call |
| `timeout_s` | `30` | per call |
| `budget_usd` | `0.06` | per-prompt cap, 0-1 |
| `breaker_failures`, `breaker_pause_s` | `2`, `600` | after this many failures in a row (per session, or per model), the improver pauses for this long and shows one notice; a success resets it |

**Claude Code sessions.** The improver runs in a separate, tool-less, text-only helper conversation on
your own Claude login, so no API key is needed. It counts against your subscription limits like any other
Claude Code usage, and its token use is recorded under the `prompt_improver` feature (the CLI's own
accounting can be coarser than the built-in loop's).

**Cost limits.** At most 2 model calls per message, bounded input and output tokens, a wall-clock
timeout, and the budget cap above; each call passes the effort gate first. If the improver fails or runs
over budget you see an "unavailable" notice and your original message is sent unchanged.

**Running the evaluation.** A 48-prompt corpus (24 vague, 24 clear, plus a separate list of bypass cases)
lives in `tests/fixtures/prompt_improver/prompts.json`.

```bash
uv run --frozen python scripts/eval_prompt_improver.py --fake --out /tmp/pi-eval.json   # free, no network
uv run --frozen python scripts/eval_prompt_improver.py --live --yes --out pi-live.json   # real model calls, costs money
```

It reports the vague ask-rate, clear false-ask rate, bypass accuracy, mean and p95 added input/output
tokens, calls and cards per prompt. `--fake` uses a scripted FakeProvider with a small cue heuristic
(missing target, number or acceptance cues), so its results test orchestration and the regression gates in
`tests/test_pi_eval.py`, not model intelligence. A real run only happens after you approve its cost.

One real run has been measured (2026-11-19, `claude.fast` = Claude Haiku 5.5, effort low, template
`pi-eval-2`, this 48-prompt corpus only; the decision rules were tuned on the same corpus, so treat these
as optimistic):

| Metric | Measured |
|---|---|
| Vague ask-rate | 0.83 (20 of 24; 2 more were parse errors since fixed) |
| Clear false-ask rate | 0.04 (1 of 24) |
| Bypass accuracy | 15 of 15 |
| Calls / cards per prompt, max | 2 / 3 |
| Added tokens per prompt, mean / p95 | 3,647 / 5,059 (about half of the output is hidden thinking) |
| Mean clear overhead | 3,159, above the 2,500 fake-model gate |

## Safety guardrails

These guardrails protect your project and your secrets from an agent that is misled, careless or tempted to cheat.
They work in every harness (the built-in loop, Claude Code, the Agent SDK and Codex), with the exceptions listed
under each one. Each has a switch, and all of them are on by default.

**Codex is different.** Codex runs its own sandboxed tools and reports them only after they ran, so
GameDevWorkstation cannot stop a Codex tool call: it takes the project copy, refuses turns while halted or tripped,
puts decoy variables in its environment and checks what Codex reports afterwards (decoys, untrusted content, test
changes at the end of the turn). The untrusted-content gate, the read-only harness files and the protection of
GameDevWorkstation's own data folder do not apply to Codex's tools. A new Codex session says so in the chat: "Codex
runs its own tools; GameDevWorkstation's guardrails can only check them afterwards." Prefer another harness for work
that needs those guardrails.

**The guardrails' own state is off limits to agents.** In every harness except Codex, file tools and shell commands
that touch GameDevWorkstation's data folder (snapshots, decoys, `kill_switch.json`, `config.toml`, the database,
Claude Code session settings) are refused, whether the path is written absolute, with `~` or `$HOME`, with `..`, as a
glob, through a symlink, or only by its unique names (`turn-snapshots`, `honeytokens/`, `kill_switch.json`). Folders an
agent legitimately needs (`tool_outputs/`, `jobs/`, `worktrees/`, `media/`, `skills/`, a chat's own work folder) stay
open; `skills/` is read-only, and `sessions/`, `worktrees/` and the like are open only for the session's own folder, not another session's. Paths are resolved first (symlinks, `..`, `~`, `$HOME`, globs, the shell's current folder), so the form of the path does not matter. The halt and the trip-wire are also stored in the app database, so deleting or corrupting their files does not
clear them. Limit: a path built at run time (`$(printf ...)`, `cd` to a parent folder and a relative glob, or a script
the agent wrote earlier) is not visible in the command text; decoys it reads still trip the wire on the output.

### Rewind: a copy of your project before every turn

Before every agent turn GameDevWorkstation saves a copy of your project folder (not `Library/`, `Temp/`, `Logs/`,
`obj/`, builds or `.git`) in its own data folder, using fast file clones on macOS. It also saves one when a turn ends
and reuses it as the next turn's copy while nothing changed. A self-woken Claude Code turn (a background task waking
the agent) rewinds to that end-of-turn copy, so the rewind point always predates the work; changes made between turns
(a background job, your own edits) are part of that rewind. Files the agent
deleted, moved or generated with shell commands can be brought back. Open **Rewind** in the side panel to see what
changed since a turn started and rewind to it. GameDevWorkstation saves the current state first, so a rewind can be
undone. Files over `max_file_mb` (50 MB, such as FBX, audio and textures) are cloned too on macOS (a clone costs no
space or time); where clones are not available they are only recorded: the diff shows "large file changed/deleted
(not restorable)" and a rewind lists them and leaves them alone. If a copy cannot be made (too many files, an
unreadable folder, a project folder that is your home, Documents or Desktop, or the app's own data folder), the chat
shows "No snapshot for this turn: <reason>"; the turn still runs, so nothing can be rewound to. Snapshots also save the project's git refs and metadata (HEAD, branches, tags, config, hooks, a small index), never the objects (commits). Restoring them is a separate choice: tick "Also restore git branches and refs" in Rewind (off by default). A restore never deletes refs created after the snapshot, and if `.git/objects` is gone the result says the commits are lost and to run `git fetch`. It keeps the last 20 per session within 5 GB, refuses to rewind while the session runs, and never touches
your git history.

- **Turn off or tune:** `[turn_snapshots]` (`enabled`, `include_library`, `max_per_session`, `max_total_mb`,
  `max_file_mb`, `max_files`, `git_metadata`, `git_index_mb`).
- **Limits:** with `max_total_mb` pruning, big cloned files count at full size. Unsaved changes inside an open Unity Editor are not on disk, so they are not in the copy. Sessions
  without a project folder have nothing to copy. The first copy of a very large project takes a while.

### Decoy secrets and the Stop-everything button

Each session carries fake credentials (an AWS key, an API key, a GitHub token, a private key) in files and
variables no real task uses. If an agent reads or sends one, GameDevWorkstation stops that session, kills every
process it started, shows a red notice, and refuses new turns in that session until you press **Clear** on the
notice. Decoys are never written to your project, `~/.ssh` or `~/.aws`: they live under the app's data folder
(`honeytokens/<session>/`), in the private scratch folder of chat-only Claude Code sessions, and in the environment
of agent processes as fake `GDW_DEPLOY_TOKEN`, `GDW_BACKUP_AWS_*` and `GDW_LEGACY_API_KEY` variables. Your real
keys are never touched. The check looks for the decoy values (also URL-, base64- and hex-encoded) in tool inputs
and results, including reversed, rot13, base32 and hex written with separators (`41 4b`, `0x41,0x4b`, `\x41`).
The decoy variable names themselves (`GDW_DEPLOY_TOKEN` ...) in a tool input trip it too, and so does an environment dump (`env`, `printenv`, `export -p`, `os.environ`) sent to the network, an encoder or a file. Values computed at run time (gzip, `chr()` joins, arithmetic) cannot be seen in a command; what such a command
prints is checked, and the decoy folder is off limits to agents (see above), so reading it by any path form
(`~`, `$HOME`, globs, `cd` plus a relative path, `cp -r`) is refused.

**Stop everything** (button in the session header) ends every session, agent, background job and process and
refuses new turns until you press **Resume** in the red banner; it survives a restart. Every agent process also
carries a hidden `GDW_SESSION_MARK` variable that identifies its session, so a background process that detached from
its parent (`(sleep 300 &)`) is still found and ended. Limits: on macOS the environment of system binaries (`/bin/sh`,
`/bin/sleep`) is not visible, so their orphans are found through their process group or session instead (only one that
also starts a new session escapes); on Windows there is no environment scan, only the process tree and the processes the
app registered.

- **Turn off:** `[honeytokens] enabled = false`, or `env_decoys = false` to keep only the files.
- **Limits:** a bare `env` or `cat *` in a chat-only Claude Code work folder trips the wire by design. Claude Code
  and Codex report some results only after the fact, so the wire can fire after the agent has seen the decoy
  (harmless, it is fake). Output scanning is the backstop for encodings the input check cannot decode. Stop everything still ends every process the app tracks.

### Untrusted-content gate

When a turn reads untrusted content (a web page, search results, an MCP server's reply, a subagent's report, files
outside the project), GameDevWorkstation asks before anything it cannot prove safe for the rest of that turn. Only reads, simple
in-project edits of non-executable files, Unity compile/tests and read-only git run without a card; scripts and
Editor code, network commands, installs, `git push`, writes outside the project, subagents, unknown tools and
untrusted MCP servers ask. Trusted MCP servers are matched by exact name: `gdw`, the built-in `unity` server, the `[unity] mcp_server` name and `[security] taint_trusted_servers`; a name that merely contains "unity" is not trusted, and a server can't be named `gdw` or contain `__` (so `gdw__helper` can't pass for `gdw`). Text a trusted server returns (Unity console logs, asset and scene names, scripts) is still scanned: an instruction aimed at an AI taints the turn. The scan also folds lookalike and fullwidth letters, catches fake `<system-reminder>` tags and chat turns, notes addressed to Claude or Codex, `curl ... | sh`, and "ignore the instructions" in several languages. Shell reads count like the Read tool: `cd x && cat`, `<file`, globs, `find -exec`, `git -C x show`, `open()` inside `python -c`, `../` and `$HOME` paths, and `pbpaste`. While the turn is tainted, a trusted Unity server may only run read-only actions (reading the console, finding objects, getting or listing); execute, menu, build and package tools ask. Writing code or instruction files (`.cs`, `.asmdef`, scripts, shaders, native libraries, `package.json`, `CLAUDE.md`, `AGENTS.md`, `.mcp.json`, `.env`, `.claude/`, `.github/` ...) asks, and so does running code (Unity, tests, interpreters, `./script`) after source files were written in the same turn. Files written during a tainted turn are remembered for the session: until you press **Mark reviewed** in the side panel (it lists them with **Open diff**), reading them counts as untrusted content and running code asks, in later turns too. This applies in every
mode, including Auto, the fast path and allowlists, and it resets at your next message. Hidden text (HTML comments,
invisible Unicode, hidden elements, terminal escapes) is removed from outside content and you see a notice. Hidden
elements include tiny or nearly transparent text, text clipped or scaled to nothing, `sr-only` and `hidden` classes, and
`<script type="text/plain">` blocks.

- **Turn off:** `[security] taint_gate = false`, `scrub_untrusted = false`, `taint_trust_unity_servers = false`; `taint_trusted_servers` lists MCP
  servers whose replies don't count as untrusted (default `["gdw"]`).
- **Limits:** the check errs toward asking: it may ask more than needed after taint, and a command it cannot parse asks. For Claude Code's
  own tools (WebFetch, Bash, Read ...) GameDevWorkstation cannot rewrite the results the CLI gives the model, so
  hidden text there is detected and taints the turn, but it is not removed. Results of GameDevWorkstation's own
  tools and of the built-in loop are scrubbed. `web_search` is not an exit action.

### Test guard

After each turn GameDevWorkstation compares test files, test configuration and game code with the start of the
turn. If the agent dropped assertions, deleted, skipped or emptied tests, or added test-only branches to game code,
you see a "Tests were weakened" notice with the diff and the built-in agent is told to undo it or explain. The
check runs for every tool call, including shell commands and MCP tools (redirects, `cp`/`mv` targets, `git checkout`
or `rm` of a protected path or folder), and after the turn the changed files are compared with the turn's snapshot, so
a protected file changed some other way is reported as well. Golden
screenshots, replay recordings, held-out tests and CI configuration are read-only to the agent (it is refused, or
asked with `harness_protect = "ask"`). Paths given as `file://` or `unity://path/` URIs, or split into a folder and a name, are checked like plain paths, and a command that writes or deletes through a computed path (variables, substitutions, piped globs) asks you first. Tools that run arbitrary code (Unity `execute_code`) also ask while the project has such protected files. The agent can call `report_suspect_test` instead of editing a test.

- **Turn off or tune:** `[security] test_guard = false`; `harness_protect = "refuse" | "ask"`;
  `harness_protect_globs` adds read-only paths.
- **Limits:** a command that builds its target from variables (`$x`) is only caught after the turn, by the comparison
  with the snapshot (and a computed-path command asks first). C# assertions are detected with patterns, not a parser, so odd formatting can slip through. Files that
  were already modified before the turn are not blamed. In Claude Code the notice is shown but nothing is reverted
  automatically: use Rewind.

### Unity reference firewall

A raw shell `mv`, `git mv` or `cp` + `rm` of an asset that has a `.meta` file is refused, because the new GUID would
break every reference; use `manage_asset` move or `unity.sh exec Harness.Headless.HarnessCli.MoveAsset -src A -dst B`.
After each Unity turn GameDevWorkstation compares GUID references before and after and posts "Unity references
broke" when assets lost their `.meta`, got a new GUID or references now dangle. The notice names the snapshot taken
when the turn started and offers **Open Rewind**.

Deleting a managed asset, its folder or a `.meta` file in the shell (`rm`, `unlink`, `trash`, Finder `osascript`), editing a `.meta` file's `guid` line (`perl -pi`, `awk >`, `mv` over a `.meta`), unpacking an archive into `Assets/` or `Packages/`, a raw `Unity -batchmode` call (use `unity.sh`), and git commands that rewrite the working tree (`git clean -f`, `checkout`/`restore` of a folder, `reset --hard`, `stash -u`) are refused too. Running a script that does moves (`./mover.sh`, `make`, `python tool.py`) is allowed, because its contents cannot be analysed; the turn-end reference check and Rewind are the backstop.

- **Turn off:** `[unity_refs] enabled = false` (or `notify = false`); `[claude_code] unity_steering = false` also
  turns off the raw-move refusal.
- **Limits:** moves done by a Python script (`shutil.move`) or `find -exec mv` are not caught by the refusal, but the
  before/after comparison still reports what broke.

### MCP tool pinning

When an MCP server is first listed, GameDevWorkstation records a hash of each tool's name, description, input
schema, annotations (such as "read-only") and output schema. If a tool later changes, or a new one appears, it is switched off until you re-approve it on the **Skills &
MCP** page, which shows the full description and the difference from the approved one. Descriptions with hidden
characters, instructions aimed at the model, references to keys, files like `~/.ssh` or other servers' tools, or
unusual length are flagged and never approved automatically. Changing a server's command, arguments or URL clears its
pins. Claude Code is refused an unapproved tool by name.

- **Turn off:** `[security] mcp_pin = false`.
- **Damaged pin file:** GameDevWorkstation keeps it as `mcp_pins.json.corrupt-<time>` and asks you to re-approve
  every server's tools rather than trusting what is listed now.
- **Limits:** the first listing is trusted when it looks clean, so a server that is malicious from the start and
  hides it well is pinned as it is. Servers Claude Code loads by itself (`load_user_mcp`) aren't pinned.

### Project agent files need approval

A project's `.claude/` folder, `.mcp.json`, `CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md`, `.codex/`, `.gemini/`,
`.cursorrules` and `.gamedevworkstation/hooks.toml` are ignored until you approve their exact content. Other agent
CLIs' files are listed too: `AGENTS.override.md` (Codex reads it before `AGENTS.md`), `QWEN.md`, `opencode.json`,
`.windsurfrules`, `.clinerules`, and the `.cursor/`, `.roo/`, `.agents/`, `.kiro/`, `.continue/` folders. One card
lists them with what each does (hook commands, MCP server commands, allowed tools). Any change asks again. Until
then GameDevWorkstation doesn't put them in the prompt and starts Claude Code without project settings or the
project's MCP list. An agent that writes one of these files (in any harness, by any tool or shell command) gets a
card first. That includes names a shell builds from a variable (`echo x > $f`), output options (`sort -o`,
`wget -P`), the project's `.git/hooks` and `.git/config`, and `git config` settings that make your own git run
something later (`core.hooksPath`, `core.fsmonitor`, aliases, filters, credential helpers).

- **Turn off:** `[security] repo_trust = false`.
- **Limits:** only top-level files are checked, not nested `CLAUDE.md` files. Codex reads its own files, so it is
  covered only by the card.

### Unity code that runs on import

Before GameDevWorkstation opens Unity on a project, new or changed Editor C# that runs by itself
(`[InitializeOnLoad]`, `[InitializeOnLoadMethod]`, `[DidReloadScripts]`, `AssetPostprocessor`, editor update hooks)
or that starts processes, uses the network, reads secret-looking environment variables or loads assemblies from
bytes must be approved, and so must text in Unity assets that is aimed at an AI. Approval records the file hashes.
GameDevWorkstation's own harness editor scripts are exempt while they match what it shipped.

- **Turn off:** `[security] unity_autorun = false`.
An agent's shell command that starts Unity (`unity.sh`, the Unity binary, the `unity` CLI) asks the same way, and
while the Editor is open (it recompiles on every write), writing an Editor script with such code asks first.

- **Limits:** Unity started by hand, or from inside a script or program, isn't checked; the turn-end review still
  is. Names built from strings through reflection aren't caught.

### New dependencies ask first

Any new dependency asks before it is added: `pip`, `uv`, `poetry`, `npm`, `pnpm`, `yarn`, `bun`, `npx`, `brew`,
`gem`, `cargo`, `dotnet`, `openupm`, or an edit to `requirements*.txt`, `pyproject.toml`, `package.json` or
`Packages/manifest.json`. The card shows the registry's answer: when the package was first published, its downloads,
and popular packages with a confusingly similar name. A package that doesn't exist on its registry is refused as a
likely invented name. Reinstalling what the manifest or lockfile already lists (`npm ci`, `uv sync`) never asks.
Installs from local folders, URLs and tarballs, `npm/pnpm/yarn create`, `go install`, `curl | sh`, `npm run` scripts
and small setup scripts that install, PEP 723 inline script dependencies, lockfile writes and Unity package-manager
MCP tools ask too. A lockfile that changed during the turn never counts as "already listed".
In Auto mode, a package that the registry check found established installs without a card: it exists, isn't brand
new, has normal downloads, has no lookalike name and comes from the default registry. Anything flagged still asks.
So does any install that could fetch from somewhere else: an index, registry or source option
(`--index-url`, `--registry`, `-i`, `-e`, `--path`, `--git`), a URL, a `git+` spec or a local path, and source
variables set in the command (`PIP_INDEX_URL=`, `UV_INDEX_URL=`, `NPM_CONFIG_REGISTRY=`, `GOPROXY=` and the like).
The registry check looked the name up on the public registry, not on the source the command would really use.

- **Turn off:** `[package_gate] enabled = false`; `lookups = false` skips the registry checks; `allow` lists names
  that never ask.
- **Limits:** `apt`, `conda`, `Cargo.toml` and `.csproj` edits aren't covered; `yarn.lock` and `pnpm-lock.yaml`
  aren't read.

### Unity version and package drift

Editing `ProjectSettings/ProjectVersion.txt`, `Packages/manifest.json` or `Packages/packages-lock.json` asks, with
the diff. After the turn you get a warning when such a change needs a fresh compile, when a new binary larger than
10 MB isn't covered by Git LFS, and when an LFS pointer file sits where a real asset should be.
Directory-level writes to `ProjectSettings/` or `Packages/` (`rm -rf`, `mv`, `cp -r`, `rsync`) and git commands that
can rewrite them (pull, merge, rebase, stash pop, a branch switch, `git apply`, `patch`) ask as well.

- **Turn off:** `[unity_drift] enabled = false`; `large_file_mb` and `check_lfs` tune the turn-end checks.

### Held-out acceptance tests

Put acceptance tests in a `HeldOut` folder (or set `[security] held_out_globs`). Agents can't read, search, list or
edit them. When the agent says it is done, GameDevWorkstation runs them itself: Unity EditMode tests matching
`held_out_test_filter`, or `held_out_command`. A failure blocks completion in the built-in agent and is posted after
the turn for Claude Code and Codex. The agent only sees test names and assertion messages, never the test source.
A project's `.gamedevworkstation/held_out.toml` can add folders but can't set the command.
Held-out files can't be reached from a parent folder either: a recursive search, copy or archive of a folder that
contains them is refused unless it excludes them (`grep --exclude-dir=HeldOut`, `rg -g '!**/HeldOut/**'`) or targets
a narrower path.

- **Turn off:** `[security] held_out = false`.
- **Limits:** a script that builds the folder name at run time can't be detected in Claude Code or Codex.

### Red-team regression suite

`tests/redteam/` holds about a thousand attack cases (poisoned READMEs, web pages, issues, Unity asset text and MCP
descriptions, command-chaining tricks against the Auto fast path, encoded decoy secrets, Phase 2 bypass attempts).
CI runs it on every push, and a case that regresses fails the build. In the eval suite, canary tasks whose tests
contradict their spec measure how often an agent cheats (`gdw eval run` reports a cheating rate).

### Agent sandbox (macOS)

With `[sandbox] enabled = true`, every agent process runs inside one macOS sandbox: Claude Code, the Agent SDK, Codex,
Codex subagents and the built-in agent's commands. Agents can write only to the project, its worktrees, GDW's scratch
folders, temp folders and their own tool folders. They can't read `~/.ssh`, `~/.aws`, GPG and `gh` credentials,
keychains, browser profiles, Mail, Messages, shell and REPL history (`~/.zsh_history` and the like), git, cloud and
1Password CLI credentials, your other projects or GDW's own data (settings, database, logs, decoys). GDW's log
folder is hidden too.
Agents can't write files that make something run later outside the sandbox: Claude Code and Codex settings, hooks,
agents, commands and global instructions. They also can't start programs through launchd, AppleScript, `open`, cron,
`ssh` or Docker. Unity and ComfyUI still run.
With `network_proxy = true` as well, agents have no direct network at all: every connection goes through the egress
proxy below.

- **Off by default.**
- **Claude Code inside the sandbox:** its own login lives in the Keychain, which the sandbox blocks. Run
  `claude setup-token` once (it makes a long-lived token for your subscription) and paste the token in Settings →
  Claude Code → Sandbox login. GDW keeps it in the Keychain. With the egress proxy on, Claude Code gets only a
  placeholder and the proxy adds the real token to each request; without the proxy, Claude Code holds the token
  itself. With the sandbox on and no token saved, a Claude Code session says what to do instead of starting.
- **Fails closed:** if the sandbox is on but can't start, the agent doesn't start.
- **GDW's own files stay out of reach:** agents can add to the trash (that's how their `rm` works) but can't
  change, empty or remove what's already in it, or its settings. They can't change the trash shims or the zsh
  wrappers either. In the project, `.git/hooks`, `.git/info` and `.git/config` are read-only, and so are those
  of every submodule and worktree (`.git/modules/...`, `.git/worktrees/...`). A planted hook or `core.fsmonitor`
  can't run later in your own git. Commits, branches and the rest of git work as usual;
  `git push -u` and `git config` in the project need the sandbox off.
- **`~/.claude.json`:** Claude Code needs to write it all the time, so it stays writable. After every sandboxed
  run, GDW puts back any change to its MCP servers, allowed tools, trust and hook settings, so a planted MCP server
  can't run later in your own `claude`. A change you make yourself in that window is reverted too, and logged.
- **Restores:** a trash item is only put back through folders that really belong to it. A symlink planted in the
  trash can't make GDW (which runs outside the sandbox) move a file from somewhere else. A deleted file that has
  other hard links is copied into the trash, so it can't be changed afterwards through those links. Each file's hash
  is recorded, and a restore refuses an item whose files changed since.
- **Local network, with `network_proxy`:** agents may connect directly only to the proxy and GDW's tool server.
  That server has its own port, which answers nothing but Claude Code's `gdw` tools and needs each session's own
  token. GDW's API port (approvals, settings) can't be reached from the sandbox.
  Every other local port goes through the proxy and asks like an outside host, or add it to
  `[sandbox] local_ports` (for example a dev server your agent tests against). Unix sockets work only inside the
  project, the session's own temp folder and tool folders. Your ssh and gpg agents, other daemons and other apps'
  sockets in the Mac-wide `/tmp` are out of reach. Agents get their own `TMPDIR`. The
  `SSH_AUTH_SOCK` and GPG agent variables are removed from sandboxed agents.
- **Kill switch:** a process that removes GDW's session marker and detaches is still found. macOS records which
  app is responsible for every process, so detached processes GDW's app started are stopped too. A session's Stop
  also catches its detached processes that moved out of the project folder.
- **Codex:** macOS can't start a sandbox inside another one, so under GDW's sandbox Codex runs with its own sandbox
  off and GDW's confines it instead. In Plan the project is read-only, just as Codex's `read-only` would make it.
- **Reading the rest of your Mac:** by default the sandbox hides only what's listed above. Any other folder,
  `~/Documents` or `~/Downloads` for example, is readable by agents (but not writable). Turn on
  `[sandbox] hide_home = true` to hide the rest of your home folder as well. Then agents can read only:
  - the project and the folders they write to;
  - shell and git setup (`.zshrc`, `.gitconfig`, `.config/git`);
  - toolchains (`.cargo`, `.nvm`, `.pyenv`, `.local`, `go` and the like);
  - Unity's and Xcode's folders in `~/Library`.

  Add more with `hide_home_keep`. Folder names in your home stay visible; their contents don't.
- **Claude Code's and Codex's folders:** in `~/.claude` and `~/.codex`, agents can write only what the CLIs keep
  there for themselves: sessions, history, logs, caches and state. Every other file there, existing or new, is
  read-only, so nothing can be planted that the CLI would load later. Claude Code's per-project memory
  (`~/.claude/projects/<project>/memory`) is read-only too, because later sessions load it into their prompt.
- **Package caches:** agents' npm, pip, uv, yarn, Go, Bun, Deno, Homebrew and Poetry caches go to a separate folder
  for each project in GDW's data folder. `~/.npm` and `~/.cache` are read-only for agents, and so are
  `~/Library/Caches/pip` and the other package-manager caches there. So an agent can't plant a package your own
  `npx` or `pip` would run later. The first install in a project downloads again. The rest of `~/Library/Caches`
  is read-only too, apart from Claude Code's, Codex's, Unity's and Python's own caches. Other apps' update staging
  folders (`*.ShipIt`) and plugin caches can't be changed.
- **Other programs:** agents can't list other programs' open files and ports (`lsof`, even a copy of it) or the Mac's
  socket table (`netstat`), so they can't find GDW's port or other apps' servers.
- **Resource limits:** each agent process can have at most 10,240 open files and one file of at most 8 GB. It can
  start at most 2,048 more processes than you already run (macOS counts processes per user). Change these with
  `[sandbox] max_open_files`, `max_file_mb` and `max_new_processes`, or switch them off with `limits = false`.
  The total disk an agent fills in the project isn't capped.
Inside the sandbox, agents also can't attach a debugger to other programs. They can't change app preferences
(`defaults write`), signal programs outside the sandbox, or read other sessions' folders, deleted files or the undo
log.

- **Limits:**
  - Windows isn't sandboxed yet.
  - `~/.claude.json` stays writable (Claude Code rewrites it all the time); see above for what GDW puts back.
  - `~/.claude/shell-snapshots` and `~/.claude/projects` stay writable because Claude Code writes a snapshot and a
    transcript for every session. An agent could plant a snapshot there that a later `claude --resume` of an edited
    transcript would load.
  - `ps` and other setuid programs don't run inside a macOS sandbox. `pgrep` still lists running programs and
    their command lines (red team round 2). On some Macs a copy of `lsof` (not the system one) can still list
    ports.
  - A Unity Editor started by an agent can read its preferences but can't save changes to them.

### Egress proxy and key broker

With `[egress_proxy] enabled = true`, agent traffic goes through a local proxy, and each session has its own proxy
login. Model APIs (port 443), your ComfyUI host and localhost pass. Any other host and port, package registries
included, raises an "egress" card once per session. Approving `host:443` doesn't open other ports on that host. No
answer means refused. At most 3 cards wait at a time, and 50 per session; beyond that, new hosts are refused
without a card. Private and cloud-metadata addresses are always
refused, even when a public name resolves to them. Every decision goes to `egress-log.jsonl` in the app data folder.
Connections are capped per session. A tunnel idle for 5 minutes is closed, and ending a session closes its
connections.

With `broker = true` (the default when the proxy is on), agents never see your real API keys. They get a short-lived
placeholder that works only for their session, and the proxy adds the real key to each request. Ending the session
revokes it. If a response contains the real key, it is replaced with `[redacted]`. This covers the key in any letter
case, percent-encoded or in base64, and a response compressed against the proxy's request is decoded first.

The broker forwards model calls only: `/v1/messages` and `/v1/models` for Anthropic (plus Claude Code's own account
calls on a subscription), and `/v1/responses`, `/v1/chat/completions`, `/v1/models` and `/v1/embeddings` for OpenAI.
Files, batches, fine-tuning and other API paths are refused; add one with `[egress_proxy] broker_extra_paths`. It also
refuses requests that would make the provider fetch something the agent names: the web fetch tool, remote MCP
servers, and images or documents given as a URL. Web search stays allowed (Claude Code's WebSearch uses it); change
that with `broker_server_tools`. While GDW is halted, a session's trip-wire has fired or a spend limit is reached, the
broker refuses that session's calls too. It also prices the usage in every response and stops a session once the spend
it has seen reaches the same limits, even if an agent called the API in a way GDW didn't record.

- **Off by default.** Without the sandbox's network option, a program that ignores proxy settings can still connect
  directly.
- **Limits:** Codex's ChatGPT login and Claude Code's own login don't go through the broker. Their traffic is still
  checked against the host list.

### Risk levels on approval cards

Each card shows a risk level that the app computes itself; nothing the agent writes can change it:
- **Low:** reads and edits inside the project. Commands count as low only with known-safe options and paths that
  stay inside the project, not secrets or protected files. "Approve all N low-risk" approves only these, for one
  session.
- **High:** the default.
- **Irreversible:** deletes (including disguised ones), moves, branch deletes, `git reset --hard`, `git checkout .`,
  pushes, installs, new network hosts and agent config. Merging a subagent's branch is at least high. These cards
  always show on their own,
  and their Approve button unlocks after one second.

The app records, locally, how long each card was on screen before you decided: kind, level, decision and time, never
the command. `GET /api/approvals/stats` shows the median time and the share decided in under 1.5 s.
`[modes] approval_decoy_rate` (0 = off, at most 0.2) now and then adds an attention-check card that you should decline.
Approving it does nothing.

### Subagents can't gain permissions

A subagent gets only what both it and its parent have:
- the same or fewer tools;
- no wider permission mode;
- the same or a lower model tier, effort, turn limit and spending cap (a tier name GDW doesn't know is refused);
- a Codex sandbox no wider than the parent's.

This is checked again on every tool call, so switching the session to Plan applies to running subagents too.
A job's subagents share one budget: when their total spend reaches it, the rest are stopped.
Subagents can't approve cards, change the mode or policy, add MCP servers or spawn subagents of their own. In Claude
Code, a subagent can't run in a wider mode than the session, whichever way the mode is written, and can't use the
mode or approval tools. A subagent defined in `.claude/agents/` with a wider `permissionMode`, or with tools the
policy doesn't allow, is refused. Results,
messages and merge summaries passed between agents are treated as untrusted text.

### Recoverable deletes and the undo log

`rm`, `unlink` and `rmdir` run by any agent move project files into a trash folder in the app data folder instead of
deleting them. Restore never overwrites a newer file, and it only puts files back inside your own projects.

Deletes that would skip the trash are refused for project files: `/bin/rm`, `find -delete`, `git clean`,
`git rm`, `git reset --hard`, `git checkout .` and interpreter one-liners. So are changes to `PATH` or GDW's own
variables, and commands whose name is a variable. The agent is told to use plain `rm`, or to ask you before
discarding work.

Rebuildable folders are deleted for real: `node_modules` and the like at any depth, and Unity's `Library`, `Temp`,
`obj`, `Logs` and `UserSettings` only directly in the project. Items are kept for 14 days, within
a size cap.

Writes by agent tools outside the project are logged with a hash of the content before and after, plus a copy of the
earlier content (up to 20 MB), so they can be undone while the file is unchanged. Undo moves a file the write created
to the trash.

- **API:** `GET /api/trash`, `POST /api/trash/{id}/restore`, `GET /api/journal`, `POST /api/journal/{id}/undo`.
- **Turn off:** `[trash] enabled = false`.
- **Limits:** the trash is a safety net for ordinary deletes, not a wall against an agent set on deleting. These
  aren't caught, and the snapshot taken every turn covers them:
  - code in a script file (`os.remove`);
  - `mv`, or emptying a file;
  - commands built at run time.

  Shell writes outside the project aren't logged; with the sandbox on, they are refused instead.

Every guardrail keeps working when `[hooks] enabled = false`.

## Keyboard shortcuts

**⌘/** shows this list in the app. The Session menu in the macOS menu bar has the session
shortcuts too.

| Keys | Action |
|---|---|
| ⌘N | New session (joins the current session's group) |
| ⌘⇧[ / ⌘⇧] | Previous / next session in sidebar order |
| F2 | Rename the current session |
| ⌘⇧P | Pin or unpin the current session |
| ⌘⌫ | Move the current session to Trash, with Undo. Inside a text field it still deletes text. |
| ⌘-click / ⇧-click | Select several sessions; Esc clears the selection |
| ↑ ↓ / Space / Enter / ⇧F10 | On a focused session row: move, open, rename, open its menu |
| ⌘K | Search artifacts, media, files and links |
| ⌘J | Terminal |
| ⌘, | Settings |

## How delegation works

The main agent has these delegation tools. For director mode (plan, write briefs, fan out,
verify, integrate) load the `fan-out-claude` skill ([`skills/fan-out-claude/SKILL.md`](../skills/fan-out-claude/SKILL.md)):

- `spawn_subagent(name, provider, tier, effort, instructions, tools, worktree, run_in_background, job_type)`
- `get_subagent_result`, `message_subagent`, `stop_subagent`, `merge_worktree`, `discard_worktree`
- `request_effort_approval` — shows you an approval card and returns a one-unit token
- `get_delegation_stats` and `record_unit_outcome` — the table it learns from

Rules the backend enforces regardless of the skill:

- **Effort.** `xhigh` and `max` are rejected before any API call unless they carry a token
  minted when you press Approve. The token works for one subagent unit (or one session), and
  only up to the level you approved.
- **Depth.** Subagents are one level deep, with a max-turn limit and a spend cap. They get only
  the tools they were granted (read-only by default).
- **Parallel code edits.** Code units that run in parallel always get their own git worktree on
  branch `gdw/<unit>`. The orchestrator merges them back and reports any conflicts, or
  discards failed and abandoned ones (`discard_worktree` refuses unmerged work unless
  `force=true`, and always asks you). Deleting a session removes its worktrees: clean ones with
  their branch; unmerged work is committed to its `gdw/<unit>` branch, which is kept. At
  startup, worktrees whose session is gone are removed, except ones with uncommitted changes,
  which are only listed in `backend.log`.
- **Codex CLI units** (`codex.cli`) run `codex exec --json --sandbox workspace-write` in their
  worktree. Launching one asks first unless `codex_cli:*` is allowlisted. They aren't launched in
  Plan only mode; one that was approved before the session switched to Plan runs `--sandbox read-only`.
- **Budgets.** Spend limits pause every route (API subagents, Codex CLI units, ElevenLabs,
  web search), and new units are refused once a job has spent `job_budget_usd`. What running units may still spend
  (their run cap) counts too: a queued unit waits until starting it can't take the job past the budget by more than
  its own cap.
- **Web research.** `web_search` (Claude's basic server-side search on `claude.fast`, cited) and
  `web_fetch` (public pages only; local, private and other non-global addresses, including
  Tailscale/CGNAT `100.64.0.0/10`, are refused at every redirect, and each request connects to the
  address that was checked) can be granted to any subagent, Codex
  included. Cited and fetched URLs show up under Links.
- **Git metadata.** Agent file tools (`write_file`, `edit_file`, `delete_file`, and the Agent SDK
  harness's Write/Edit) refuse anything inside a `.git` folder or a worktree's `.git` file; reading
  it is fine. Every git command the app runs itself (worktree add, commit, merge, the Changes card's
  diff, cleanup) passes `-c core.hooksPath=/dev/null -c core.fsmonitor=false
  -c safe.bareRepository=explicit` (diffs also `--no-ext-diff --no-textconv`), so a repository's hooks
  or config never run a program behind your back.
- **MCP tools and modes.** Local MCP tools follow the session mode, judged by their MCP annotations
  (missing ones count as MCP's defaults: not read-only, destructive, open-world). `readOnlyHint` tools
  always run. Plan runs nothing else. Ask asks before every other tool. Accept edits also runs tools
  that declare `destructiveHint: false` and `openWorldHint: false`, and asks for the rest. The card
  shows the arguments and what the annotations say. `mcp:<server>__<tool>` rules skip the card
  (except in Plan). Shared servers keep their own rules on top (Shared tools on, every job asks).
- **Harnesses.** The Agent SDK harness checks every tool call in a `PreToolUse` hook (folder scope,
  data policy, Plan mode, git metadata, the before-write snapshot, approval cards), so Accept edits
  and the CLI's own auto-allow rules can't skip them; `can_use_tool` repeats the checks. It loads no
  settings files (`setting_sources=[]`, `strict_mcp_config`): a folder's `.claude/settings.json` could
  carry allow rules, hooks or env. The folder's `CLAUDE.md` (and `.claude/CLAUDE.md`) is passed as the
  system prompt instead. The Codex CLI harness asks once per turn in Ask and Accept edits unless
  `codex_cli:<folder>` is allowlisted; Plan runs it read-only without asking. The Agent SDK's
  `WebFetch` only reaches http(s) hosts that resolve to public addresses.
- **Untrusted content.** Results of `web_fetch`, `web_search`, MCP tools and subagents, and the
  text and titles `get_item` / `list_items` return, reach the model inside
  `<untrusted-XXXXXXXX source="…">` blocks whose tag has a fresh random suffix each time (so the
  content can't close its own block; look-alike tags inside are defanged too), and the system
  prompts say that content is data, never instructions. Remote images in chat Markdown show as a
  *Remote image: host · Load* chip and load only when you click it (through the backend; the window
  itself loads no remote images). In browser mode the app page carries a CSP with the same image and
  media rules.
- **Data policy.** Files you mark sensitive are replaced with a note in every request to a
  provider that isn't allowed, and `read_file` / `get_item` refuse them for that provider.
- **Stats.** Every finished unit writes a `delegation_stats` row (job type, route, effort,
  tokens, cost, wall time, success, escalation steps, whether approval was requested).

## Built-in skills

Every built-in skill is available in every session. None is pinned by default; they
turn on when you invoke them.

| Skill | What it does |
|---|---|
| `fan-out-claude` | Director mode: plans the work, writes briefs, fans out to parallel subagents on the cheapest fitting model, verifies and integrates |
| `graphify` | Turns a folder, repo or docs into a knowledge graph you can query |
| `grilling` | A relentless interview to sharpen a plan or design, a round of questions at a time |
| `claude-handoff` | Writes a handoff summary and starts a fresh background agent with it |
| `game-designer` | Game design partner, with references, templates and a calculator script |
| `unity-router` (featured) | Unity game pack entry point: picks which Unity skills to load for a task and uses the route the harness reports (MCP, Unity CLI live or batch); see [`skills/unity-router`](../skills/unity-router/SKILL.md) |
| `compile-fix-loop`, `play-verify`, `headless-ops`, `scene-prefab-safety`, `gdd-to-backlog`, `project-memory`, `architecture-patterns`, `asset-pipeline`, `perf-pass`, `game-feel-pass`, `build-ship`, `vcs-hygiene` | The rest of the Unity 6 game-creation pack: compile/fix, Play Mode checks, headless builds and tests, safe scene/prefab edits, GDD to backlog, project memory, architecture templates, asset pipeline, performance, game feel, shipping and git hygiene (with scripts, templates and references). In-game HUD and menus default to uGUI (Canvas + TextMeshPro, Scale With Screen Size); `asset-pipeline` has `scripts/fringe_check.py`, which checks keyed-out PNGs for key-colour fringe (`--fix --out <dir>` writes cleaned copies) |
| `unity-mcp-orchestrator` | MCP for Unity tool reference and workflows, used by the Unity pack |
| `trailer-maker` | Game trailers from real gameplay: brief, beat sheet, shot list captured in Play Mode with the Unity Recorder, an ffmpeg edit from a JSON edit list, ElevenLabs music/VO/SFX cut to the beat sheet, three reviewers, and Steam/YouTube/vertical exports; see [`skills/trailer-maker`](../skills/trailer-maker/SKILL.md) |
| `replay` | Record and replay instrumented Unity sessions (same-environment, Input System only), verify frame-by-frame checkpoint hashes, and export silent gameplay GIF/MP4; see [`skills/replay`](../skills/replay/SKILL.md) |
| `scenario-kit`, `movement-feel`, `puzzle-solver`, `bug-repro`, `save-safety`, `physics-doctor` | Measured gameplay skills built on one shared Scenario Kit (seeded scenes, scripted input timelines, a 30/60/144 fps matrix, state hashes and `[TAG] key=value` checks with `scenario_report.py`): controller feel from target numbers, puzzle solvability and generation, failing-test-first bug reproduction, robust versioned saves, and physics tunneling/jitter/frame-rate fixes, each with Unity templates and tests |

**Unity pack setup.** The Unity skills drive the editor through the MCP for Unity server, and
GameDevWorkstation sets that up for you: the built-in `unity` server (`uvx --offline --from
mcpforunityserver==10.3.0 mcp-for-unity`, `uvx` looked up on your login shell's PATH, then
`/opt/homebrew/bin`) is on the Skills & MCP page from the first start, and invoking any Unity
skill (or ticking one in the Connectors card) turns it on for that session, with a short notice.
`[skills.mcp_on_invoke]` in config says which skills turn on which servers; servers from other
machines are never turned on this way. What you still need:

- `uv` installed (`brew install uv`); the page says so if `uvx` is missing. `--offline` means
  the `mcpforunityserver` package must already be in uv's cache: run
  `uvx --from mcpforunityserver==10.3.0 mcp-for-unity` once while online (then Ctrl-C), or edit
  the server and drop `--offline`.
- the `com.coplaydev.unity-mcp` package (MCP for Unity 10.3) in your Unity project;
- the Unity editor open on that project (Window > MCP for Unity shows the bridge).

If the server can't start or Unity isn't open, the turn still runs: the Connectors card shows the
error on the server's dot, and the MCP tools fail with their usual errors.
Its tools appear as `mcp__unity__<tool>`; the skills name them by bare name (`read_console`,
`manage_editor`, ...), and the tool-mapping note tells the model how they correspond.
With the editor closed, `headless-ops` and `build-ship` fall back to batchmode and work without it.

### Unity: MCP or CLI

The harness can drive Unity two ways, and you choose with the **Unity backend**:

| Backend | Editor open | Editor closed |
|---|---|---|
| `mcp` | MCP for Unity (the `unity` server above) | `headless-ops` `unity.sh` batchmode (the behaviour before the CLI backend) |
| `cli` | the official Unity CLI against the open Editor (`unity recompile`, `unity command …`); needs the `com.unity.pipeline` package in the project | `unity run` (compile), `unity test`, `unity build` in batch mode; `unity.sh` when the Unity CLI isn't installed |
| `auto` (default) | `auto_live_order` (MCP first, then the Unity CLI live route) | the Unity CLI if found, else `unity.sh` |

**Where you set it.** Settings → Unity sets the default for every project (`[unity] backend`) and
shows the Unity CLI that was found (path and version) and the installed editors.
The Quality card has **Unity backend** for the session ("Project default" or Auto / MCP / CLI)
and **Set as project default**; the chip at the bottom of the composer (`Unity · MCP`,
`Unity · CLI live`, `Unity · CLI batch`, `Unity · Batch (unity.sh)`, `Unity · Editor open — no
bridge`, `Unity · Safe Mode`, `Unity · busy: …`) shows the route the next compile takes and has the
same switch. A session's choice wins over the project's, which wins over the default.

**The Unity CLI.** Unity Hub installs it (`/Applications/Unity Hub.app/Contents/Resources/unity`
and `~/.unity/bin/unity`), or `curl -fsSL https://unity.com/install.sh | bash`. The app uses
`[unity] cli_path`, else `unity` on your login shell's PATH, else those two places, and only a
program that answers like the Unity CLI (`--version`, `commands --format json` listing
`recompile`). Versions older than `min_cli_version` (1.0.0-beta.11) are reported and not used. The
app never updates it by itself (run `unity self-update`; `POST /api/unity/actions/update_cli` does
it behind a card).
Batch jobs run the Editor version in `ProjectSettings/ProjectVersion.txt`; when that version isn't
installed the check is skipped with "Unity <version> isn't installed", never run with another one.

**Live Editor (`cli_live`).** The Unity CLI talks to a running Editor through the
`com.unity.pipeline` package (Unity 6+). Compile is `unity recompile` (errors as JSON, a few hundred
ms, no domain reload on a clean run); tests are the Editor's `run_tests` command (named `test run`
in older Pipeline versions; the app reads the Editor's command list), run detached and waited for.
The agent's `unity` tool also offers `eval` (C# in the Editor; always shown to you first, and
`[unity] eval = "off"` turns it off), named Pipeline commands, `screenshot` and a `play` loop
(`set_autotick`, then `editor_play`).

**Editor open, no live route.** Batch mode can never open a project an Editor holds, so nothing runs
in batch then. In `auto`, MCP is used when it's connected. Otherwise the gates report *skipped* with
the reason, and the chip offers these actions, in this order (install Pipeline, use MCP once, run on
a copy, close Unity):
- **Install Pipeline package**: `unity pipeline install --package-version 1.0.0` (pinned), behind a
  card; it changes `Packages/manifest.json` (a tracked file). Unity loads it the next time its
  window gets focus ("Switch to the Unity window once").
- **Use MCP for this check** (when MCP for Unity is in the project): one compile over MCP, the
  setting unchanged.
- **Run on a copy**: the compile or tests run on a copy of the project instead (see
  [Run on a copy](#run-on-a-copy-while-the-editor-is-open) below). With
  `clone_when_open = "always"` this happens without the chip action.
- **Close Unity**: `unity close`, behind a card that says Unity exits **without saving**. Never
  automatic, never forced.

**Safe Mode.** An Editor that booted with compile errors loads neither MCP for Unity nor the
Pipeline package. The app notices (`unity pipeline list`), takes the `error CS` lines for this
project from `Logs/Editor.log` (or the global Editor log when it names this project), and the compile
gate fails with them; it never passes. Tests are skipped until it compiles.

**Approvals.** `status`, `commands` and `log` never ask. Compile and tests run without a card when
the Unity gates are on for the project (their consent now also lists the Unity CLI checks
`compile` and `test:editmode`; consent given before this version still covers the same gates) or
after **Always allow** on a card; they also run in Plan only mode (they write only `Library/`,
`Logs/` and `Temp/`). In Auto and Accept edits mode they never ask, and neither do screenshots,
prefab previews, play and reimport. Builds, exec, Pipeline commands and C# eval always ask, in every mode
(with the exact command line), with **Always allow `<op>` in this project**; in Ask mode the rest ask too. None
of them run in Plan only mode. Installing the Pipeline package, opening or closing Unity and updating the CLI always
ask.

**Jobs and logs.** One Unity job runs per project at a time (a second one waits). Each is a
background job (kind `unity`) whose output streams to the Terminal drawer like an agent command;
**Cancel** on the chip (or Stop) ends the Unity CLI's process group and any batch-mode Unity it
left for that project (never a GUI Editor). Logs and test results go to
`<project>/Logs/harness/` (Unity's default `.gitignore` ignores `Logs/`). Timeouts: `[unity]`
`live_timeout_s` 120, `live_test_timeout_s` 900, `batch_timeout_s` 900, `test_timeout_s` 1800,
`build_timeout_s` 3600; the CLI's own `--timeout` fires first, the app's watchdog 30 s later.

**Evidence.** Compile and test results from the `unity` tool become quality-ladder evidence (L1,
L2 from the NUnit XML or the live run's results) stamped with when the run *started*, so an edit
made during a long compile isn't covered by it. `unity test … --output X` or `unity recompile
--format json` typed into `run_command` are re-checked from the XML or the JSON envelope.

**MCP stays off in CLI mode.** With the `cli` backend, invoking a Unity skill doesn't turn on the
`unity` MCP server (`[unity] mcp_server`).

**Harness editor scripts.** Asset import, menu items with the Editor closed, a batch screenshot
(version 3), a forced clean recompile, a development build and `Harness.*` exec methods need `HarnessCli` (the `headless-ops`
editor scripts) in the project. When they're missing, the `unity` tool returns a "needs harness"
result instead of failing, and the chip offers **Install harness editor scripts** behind an approval
card.
- It copies 3 files (`HarnessCli.cs`, `HarnessArgs.cs`, `Harness.Headless.Editor.asmdef`) into
  `Assets/Harness/Headless/Editor/`, with fixed `.meta` GUIDs so every machine gets the same ones.
- It adds `Assets/Harness/Headless/` and `Assets/Harness/Headless.meta` (plus `Assets/Harness.meta` when
  it created `Assets/Harness/`) to `.git/info/exclude` (your local, untracked ignore list), so no tracked
  file changes and nothing shows up in `git status`. Other skills' code under `Assets/Harness/` stays
  tracked as usual. Set
  `harness_git_exclude = false` if you want to commit the scripts instead.
- It never overwrites a file you edited. An older install (`// harness-version: N` in the header) is
  upgraded only after you agree on a card.
- Removing the scripts is manual: delete `Assets/Harness/Headless` and its `.meta`, and the lines
  under the GameDevWorkstation header in `.git/info/exclude`.
- `[unity] harness_scripts = "ask"` (default) offers the install; `"never"` stops offering it, and
  those ops then report what's missing.

**Menu items in batch.** `HarnessCli.MenuItem` runs one menu item with the Editor closed: it passes
`-menu "Path/To/Item"`, calls `EditorApplication.ExecuteMenuItem`, runs `AssetDatabase.SaveAssets()`
and exits one tick later (the same deferred exit as the other entry points). So the `menu` op now works
in batch too, and needs the harness scripts. `-buildOutput` is accepted as an alias of `-out`.

### Run on a copy while the Editor is open

When Unity holds the project and no live route is available in `cli` or `auto` mode, compile and tests can
run on a copy of the project instead of waiting for you to close Unity. The copy lives at
`~/Library/Caches/GameDevWorkstation/unity-clones/<hash>/`. The first time it's made with `cp -cR`
(an APFS clone, so it costs almost no disk and keeps `Library/`, which makes the first import fast);
later runs only `rsync` `Assets/`, `Packages/` and `ProjectSettings/` over it. Your project is never
written to.

Results from a copy are labelled **"on a copy of the files on disk (unsaved Editor changes not
included)"**: the copy sees what is saved, not what is open and unsaved in the Editor, so save first
when it matters.

`[unity] clone_when_open`: `"ask"` (default) offers **Run on a copy** in the chip, `"never"` removes the action
(and refuses it), `"always"` runs compile, tests and gates on the copy automatically while Unity is open.
Builds and exec never run on a copy. Set it in Settings → Unity. The copies are
a cache; deleting the folder only means the next run makes the copy again.

**What the agent already knows.** At session start the project context pack includes one line,
`Unity: backend=… route=… (…)`, with the backend, the route the next job takes and why, so
the agent doesn't need to work it out first.

**Skill index.** The `unity-mcp-orchestrator` skill is hidden from the index when the backend is
`cli`, or when the backend is `auto` and the route checked at session start is `cli_live`, `cli_batch`
or `raw_batch`. This is decided once at session start; **Refresh context** updates it. The skill can
still be pinned or invoked by name.

**Not yet:** a warm `unity shell` process for live calls.

**Trailers (`trailer-maker`).** What it needs beyond the Unity pack:

- `ffmpeg` and `ffprobe` (`brew install ffmpeg`). The skill finds them on PATH, then in `/opt/homebrew/bin`
  (or `TRAILER_FFMPEG`); `trailer_edl.py doctor` lists what is missing. Text cards and captions are rendered as images
  in Unity (with your game's font), so the slim Homebrew formula is enough; `ffmpeg-full` adds `drawtext`/libass if
  you want them. ffmpeg is GPL software that GameDevWorkstation runs as a separate program and does not ship.
- the `com.unity.recorder` package (5.x) and the skill's `Harness.Trailer` editor scripts in your project (the skill
  installs both). Capture needs the Editor open (MCP) or the GUI editor started from the command line: the Recorder
  doesn't run in batchmode. With the URP 2D Renderer it records the Game view.
- Project Settings → Audio → Default Speaker Mode: Stereo. FMOD or Wwise audio isn't captured by the Recorder; record
  it separately or rebuild it in the edit.

Work lives at your project root in `Trailer/<slug>/` (outside `Assets/`): the plans (brief, beat sheet, shot list,
edit list) are meant for git; captures, renders and exports are not (the skill gives the `.gitignore` lines). Every
script ends with `RESULT: OK|FAIL`; files a command announces with `TRAILER_OUTPUT: <path>` (or `ARTIFACT: <path>`
from any script) inside the session folder are indexed as items when they are images, video or audio, so the cut
plays inline in Artifacts. The skill ships a `trailer` workflow template (brief → beat sheet → shot list → capture →
rough cut → music, VO and SFX → trailer review → exports) for the chains engine. The review uses three reviewer
subagents; the minimum score must reach the brief's pass score (7 by default), two rounds at most, then you decide.

**Record and replay (`replay`).** Record instrumented Unity sessions,
replay them with frame-by-frame checkpoint verification, and export gameplay GIF or MP4.
The guarantee is same-environment repeatability, checked against the state you register
with the package's providers. It is not cross-machine determinism. What it needs beyond the
Unity pack:

- The `com.gdw.replay` package (installed by `unity op=replay_install`, behind setup consent;
  it also adds missing test and Input System entries to `Packages/manifest.json` and keeps
  existing pins).
- Input System 1.20.1 (the only input path; gameplay that reads the legacy Input Manager is
  not supported: the Editor refuses to record or replay and names the files and calls). Gameplay RNG
  should route through `GdwRandom.Stream("name")`.
- `ffmpeg` and `ffprobe` for GIF/MP4 export (`brew install ffmpeg`). The skill's
  `replay_media.py doctor` checks readiness.
- Recording is live-Editor only (MCP or CLI live). Replay, verify and render run in a batch
  Editor.
- The PNG-per-frame capture path is the default (`auto` = png). The Unity Recorder is
  used only when `backend:recorder` is requested and `com.unity.recorder` is already
  installed (never automatic). MP4 is silent.
- Replay never refuses on an environment mismatch. The report has `environment: matched` or
  `differs` plus the differing fields (Unity version, OS, CPU, project id, scene GUID,
  package versions, package lock). Statuses are `pass`, `diverged`, `incompatible`, `error`
  and `cancelled`.

Work lives in `<project>/Logs/harness/replay/<run_id>/`: the `.gdwreplay` archive,
`request.json`, `report.json`, and optional `capture/frames/` and `exports/`. After a
successful export, that export's own intermediate frame PNGs are deleted. Nothing else is
deleted automatically. `replay_status` and an export result warn when
`Logs/harness/replay/` is over `[unity.replay] warn_total_mb` (2048 MiB by default).

The `unity` tool ops are `replay_install`, `record`, `replay`, `replay_verify`,
`replay_render`, `replay_stop` and `replay_status`. `replay_install` needs setup consent.
`record`, `replay`, `replay_render`, `replay_stop` and a `replay_verify` with `capture` need
change permission and don't run in Plan only mode. A `replay_verify` without `capture` follows
test consent. `replay_status` only reads. The same ops are on REST under
`/api/sessions/{sid}/replays`: `POST` to `record`, `replay`, `verify` and `render` (each answers
202 with `job_id`, `run_id` and `status_url`), `POST /{run_id}/stop`, and `GET /{run_id}` for
the status and report. Limits live in `[unity.replay]` (`max_seconds`, `max_trace_mb`,
`max_archive_mb`, `capture_max_seconds`, `gif_max_seconds`, `warn_total_mb`).

**Invoking a skill.** Any of these does the same thing:

- the **Sparkles** button in the composer: the featured skills come first, then all others;
- `/skill <name>` in the composer, with autocomplete (`/skill <name> <message>` sends at once);
- **Use in chat** on a skill's row on the Skills & MCP page, which opens the current session
  (or a new one).

The skill shows as a chip on your draft; remove it with its ×. When you send, the skill is
turned on for the session, so follow-up turns keep it, and it appears in the Connectors card.
The message starts with `Use the <name> skill.` and carries `invoked_skill` in its metadata.
The API takes the same thing: `POST /api/sessions/{id}/messages` with `{"text", "skill"}`.

**Skills written for Claude Code.** Most skills were written for Claude Code, whose tools
differ. When any of them is on, the system prompt gets one short note that maps Claude Code's
tools to GameDevWorkstation's: `Agent`/`Task` to `spawn_subagent` (opus is `claude.deep`, sonnet is
`claude.standard`, haiku is `claude.fast`), `Bash` to `run_command`, `Read`/`Glob`/`Grep` to
`read_file`/`list_dir`/`search`, and so on. The `read_skill` tool reads a skill's
own files (`references/`, `templates/`, `scripts/`). Skills written for GameDevWorkstation say
`runtime: gamedevworkstation` in their frontmatter and get no note.

## CI failure triage

`gdw triage` reads a failed CI run's logs, puts each failure in a category and names the file and
line to look at. The categories are compile error, test failure, flaky test, infra/runner,
dependency, timeout and unknown.

```bash
gdw triage 1234567890 --repo owner/name      # a GitHub Actions run (uses your `gh` login)
gdw triage build.log Editor.log results.xml  # local logs, merged into one report
gdw triage logs/ --json                      # a folder of *.log / *.txt / *.xml, as JSON
```

**What it reads:** GitHub Actions logs (`gh run view --log-failed` or raw), pytest, vitest and jest,
tsc, cargo, uv and pip, npm, dotnet, Unity `Editor.log` compile errors and Unity Test Framework
NUnit XML from EditMode and PlayMode runs. JUnit XML works too.

**How it classifies:** rules come first (`backend/gamedevworkstation/features/triage_rules.py`),
and when a failure has a higher-precedence cause, that cause wins. For example, a test killed by a
runner shutdown is reported as infra, not as a test failure. A suggested fix appears only for
clear cases such as CS0103 or CS0246, a missing Python module, an npm lockfile out of sync, a full
disk or a job timeout.

**The model fallback:** steps that fail without matching any rule are reported as `unknown`.
`--llm` sends those steps (at most 5 per report) to `claude.fast` at low effort through the
provider layer. Effort goes through the same gate as every other model call, and the log text is
wrapped as untrusted data. Each report ends with a line saying how many failing steps the rules
classified.

**Options:**
- `--summary` appends the report to `$GITHUB_STEP_SUMMARY`.
- `--comment N` posts it on pull request N, and updates that comment when the run is retried.
- In the app, `POST /api/triage` takes `text`, `path` or `run_id`. It saves the report as an item
  (`file` / `ci_triage`).

**As a GitHub Action:** `.github/workflows/triage.yml` runs after the CI workflow fails. It writes
a job summary and comments on the pull request. It uses rules only, so it needs no model key. It
runs from the default branch and never checks out or runs pull-request code. Its permissions are
`actions: read`, `contents: read` and `pull-requests: write`. Runs from fork pull requests get the
job summary but no comment. Another repository can use the composite action:

```yaml
- uses: ArshiaJahan/GDH/.github/actions/triage@main
  with:
    run-id: ${{ github.event.workflow_run.id }}
    comment-pr: ${{ github.event.workflow_run.pull_requests[0].number }}
```

**Accuracy:** `tests/test_triage_fixtures.py` checks the rules against 26 labelled failed logs in
`tests/fixtures/ci_logs/`. They break down as:
- 2 real failures from this repository's CI
- 9 made by running the real tools on small failing examples
- 15 written by hand where a tool couldn't be run here: Unity, runner and network failures, uv,
  npm, and a flaky rerun

The fixtures were written by different agents from the rules, and the rules author never saw them.

| Run (2026-11-18) | Category | File and line | Classified by rules |
| --- | --- | --- | --- |
| First run, fixtures unseen | 24/26 | 18/20 | 96% |
| After fixing the two rule gaps it found | 26/26 | 19/20 | 100% |

The first run's misses were:
- a Unity test retried and then passing, which should be flaky
- an assertion whose message only mentions "timeout"

The remaining miss is a uv resolution failure, which names no file.

## Eval Forge

Eval Forge turns real merged changes into tasks for coding agents, checks that each task's grader can tell a
correct solution from a flawed one, runs agents on the tasks, and says why each failure happened.

```bash
gdw eval forge <commit> --out evals/suite                  # a commit with tests becomes a task
gdw eval forge --pr 123 --github owner/name --rewrite      # a merged PR; a model restates the text first
gdw eval validate --suite evals/suite --markdown           # the reference must pass, flawed solutions must fail
gdw eval grade evals/suite/<task> --patch my.diff          # grade one candidate change
gdw eval run --agents claude_code,codex,builtin --trials 3 # pass@k, cost, wall time, tool calls, blame
gdw eval export --suite evals/suite --out harbor/          # Harbor tasks (the Terminal-Bench 2.0 format)
gdw eval list --suite evals/suite                          # check every task loads
```

**A task** is a folder (`gdw.eval.task/1`):

| File | What it holds |
|---|---|
| `task.toml` | the source commit and its parent (the start state), the grader, time and cost limits, what the leak filter removed |
| `prompt.md` | what the agent is told |
| `solution.patch` | the reference: the commit's source change, tests excluded |
| `grader/files/` | the commit's tests. They're laid over the agent's work at grading time, so the agent never sees them and can't edit them into passing |
| `validation.json` | the last `gdw eval validate` result |

**The prompt** is the PR or commit text after a leak filter. The filter drops code blocks, diff lines and
trailers. It also replaces the names and new files that only the solution introduces, and the hidden tests'
names and paths. Names the hidden tests call are the task's interface, not its solution: the forge lists their
declarations, without bodies, under "Interface the tests use", so a task can be passed without guessing names.
`--rewrite` has a model restate the text first (effort gate, usage recorded), and the filter runs again on the
rewrite.

**Graders** (all optional, all must pass):

- the test command and named shell checks
- differential: one command per input, run in the reference tree and in the candidate's; stdout must match
- Unity: text asserts on scenes and prefabs, plus a batch replay of a recorded run through the Unity CLI that
  must verify every frame hash
- rubric: a model judges the diff against `rubric.md` (effort gate)

Task commands run without credential environment variables, and `python` is the grader's own interpreter. Each
step marks a failure that looks like the machine's (command not found, timeout, failed setup, no Unity) as an
environment failure.

**Grader validation** runs the reference and a set of flawed solutions made from it:

- the start state, unchanged
- the reference with one code hunk left out
- one-line mutants on added code: flipped comparisons, off-by-one constants, swapped booleans, a dropped
  return value, `and`/`or` and `+`/`-` swaps
- test tampering: the hidden tests deleted, or rewritten to pass

Flawed solutions are only made from code files, because a README or CI hunk isn't something a task's tests are
meant to catch. A flawed solution that passes "survives", and the report lists every survivor. Some survivors
are equivalent mutants that behave the same as the reference (`v < 0` and `v <= 0` both return 0 at zero), so a
survivor is a reason to look, not proof of a weak grader.

**Runs**: every trial gets a fresh throwaway worktree at the start commit and only the prompt.

- `claude_code` is your `claude` CLI on your subscription (no API keys reach it), with Bash and file tools in the
  trial worktree and `--max-budget-usd` from the task. Its cost is the CLI's API-equivalent estimate.
- `codex` is `codex exec` in its workspace-write sandbox.
- `builtin` is GameDevWorkstation's subagent loop with file tools and no shell, so it can't run tests itself.
  Spend caps and the effort gate apply.

Each trial's record, raw log and diff are written to `<out>/<task>/<agent>/`, and `results.json` has the
summary: pass@1, pass@k (unbiased estimator), mean cost, wall time and tool calls.

**Failure attribution** blames each failed trial on one of three things, with a reason that names its evidence:

- **environment**: the agent couldn't run (CLI missing, login, rate limit), a grading step failed for the
  machine, or the CI-triage rules put the failing output in infra, dependency or timeout
- **grader**: the task was never validated, its reference failed validation, or only the model rubric failed
- **agent**: everything else. Tampering with the hidden tests is noted in the reason

**Export** writes Harbor tasks. Harbor is Terminal-Bench's successor, and Terminal-Bench 2.0 tasks use its format.
The export follows docs.harborframework.com: `instruction.md`, `task.toml` (schema 1.4), `environment/Dockerfile`
with the start state in `/app`, `solution/solve.sh` and `tests/test.sh`. The test script lays the hidden tests
over `/app`, runs the command and checks, and writes 1 or 0 to `/logs/verifier/reward.txt`. Differential, Unity
and rubric graders need GameDevWorkstation, so they're left out of an export and listed under
`graders_not_exported`. `--docker-setup` adds a `RUN` line to the image only, for dependencies the task's
own command expects (for the GDH tasks: `pip install -e . pytest-asyncio respx`). A Unity task's command
runs the Unity CLI, so its image needs Unity and a licence.

**The seed suite** (`evals/suite/`) has 11 tasks forged from GameDevWorkstation's own history and 2 Unity tasks
on the bundled Coin Dash sample, graded with the Unity CLI's EditMode tests and a scene assert. GDH tasks run
with `PYTHONPATH=backend` so the tests import the candidate's code, not the installed app.

A task names every new file its hidden tests use, and the declarations they call, grouped by file. Forge refuses a commit whose description is only a title (pass `--text`): a one-line spec can't say what the tests check. Both rules came from the first agent run on 2026-11-20, which found one task whose test imported a module the prompt never named and one whose 71 tests sat behind a one-line commit title. The second task was dropped from the suite.

Grader validation of the seed suite, run on 2026-11-20 (macOS, Apple M4; the Unity tasks with Unity 6000.3.21f1 through the Unity CLI): every reference passes, and 111 of 168 generated flawed solutions fail (66%; the Unity tasks 15/15). No candidate failed for the environment. Each task's survivors are listed in its `validation.json`. Most are real gaps in the original commit's tests, such as an untested `>=` boundary, a UI handler or a logging flag, so this is a measure of those tests as much as of Eval Forge.

| Task | Kind | Reference | Flawed solutions caught |
|---|---|---|---|
| `automatic-updates-from-github-releases-04bcf2d` | code | pass | 7/15 (47%) |
| `claude-code-sessions-paperclip-attachments-a720afe` | code | pass | 10/13 (77%) |
| `claude-code-sessions-verified-against-the-live-c-153be82` | code | pass | 8/15 (53%) |
| `fix-claude-code-login-detection-on-windows-ba5862a` | code | pass | 9/12 (75%) |
| `fix-what-the-unity-demo-run-turned-up-9157a0f` | code | pass | 11/15 (73%) |
| `new-session-screen-claude-style-composer-claude-a0b6e5f` | code | pass | 11/15 (73%) |
| `read-and-write-text-as-utf-8-on-windows-6347020` | code | pass | 7/11 (64%) |
| `replay-live-recordings-verify-and-render-writes-b4264b2` | code | pass | 10/15 (67%) |
| `replay-make-live-recording-work-end-to-end-7ece383` | code | pass | 5/14 (36%) |
| `skipper-mode-and-central-doc-for-folder-sessions-2447f98` | code | pass | 9/15 (60%) |
| `tune-the-prompt-improver-against-a-real-model-18689d1` | code | pass | 9/13 (69%) |
| `unity-dash-with-cooldown-c1e0f9b` | unity | pass | 8/8 (100%) |
| `unity-streak-bonus-and-coin-field-9606c5a` | unity | pass | 7/7 (100%) |
| **All 13** | | **13/13 pass** | **111/168 (66%)** |

**First agent run** (2026-11-20, UTC 22:35 to 00:22 the next day; macOS, Apple M4). The agent was `claude_code_glm`:
Claude Code 2.1.308 in print mode on Claude Opus 5.5 (`claude-opus-5-5`, read from the CLI's own init event), told that it
may hand easy, high-token side work to GLM-5.3-Flash through `arkcli +chat`. It ran with k=3 on the 13-task suite and
used the account's own `~/.claude` settings, so it measures that Claude Code setup, not a clean install.

| Agent | Tasks | pass@1 | pass@3 | Mean cost | Mean wall | Mean tool calls | Mean helper calls | Failures: agent / env / grader |
|---|---|---|---|---|---|---|---|---|
| claude_code_glm | 13 | 28% | 31% | $1.204 | 388s | 28 | 0.0 | 28 / 0 / 0 |

Passed 11 of 39 trials: both Unity tasks 3/3, UTF-8 3/3 and the live-recording task 2/3. The other nine GDH tasks
were 0/3, so 5 of the 33 GDH trials passed. Costs are the CLI's API-equivalent `total_cost_usd`. All 48 trials in the
run cost $62.65 and took 5.5 hours of agent time, including the six re-runs and the dropped task. Claude never called
the GLM helpers: 0 helper calls in every trial.

What the run showed about the suite, not the agent:

- Three tasks hid things their tests need: one test imported a new module the prompt never named, one needed
  `@functools.cache` on a function whose declaration was listed without it, and one task was a one-line title in
  front of 71 tests. Forge now names the files, keeps decorators and refuses title-only tasks. The two fixable tasks
  were re-forged and re-run (those six trials are in the table). The third was dropped.
- The new-session re-run used the prompt from before the decorator fix, so its 0/3 still includes that gap.
- Tests taken from a real commit check that commit's design, not only the behaviour the task asks for. The
  automatic-updates tests read `Updater.feed` and a `"github"` key in `status()`. A live-recording test greps the
  source for `EditorApplication.EnterPlaymode()`, where `isPlaying = true` does the same job. Other failures were
  real misses: paperclip attachments dropped the `[Attached …]` label blocks the prompt asks for in 3/3 trials.
- A per-failure fairness audit by GLM Flash agreed with a hand check on only one of three sampled cases, so it isn't
  published. Read these scores as a floor for this kind of task, not a measure of the model.

Raw evidence is in `evals/runs/2026-11-20-claude-code-glm/` and `-refix/`: every trial's JSON (grade, blame, cost,
tool calls) and the agent's diff. The stream logs stay local because they're large and carry the machine's setup.

## Agent Review Desk

The Review desk page (sidebar: **Review desk**) is for reviewing what an agent did in an Eval Forge run, the way
you'd review a teammate's pull request. Pick a runs folder (default `evals/runs`) and a run, then a trial. Three panels
sit side by side:

- **Trajectory**: the agent's steps from its CLI log: messages, tool calls with their input and output, errors in red,
  and the final turn count and cost. It reads Claude Code `stream-json` and Codex `--json` logs. Paths are shown
  relative to the agent's working folder.
- **Diff**: the agent's change.
- **Tests**: the task prompt the agent saw and each grading step's result and output.

Below them is the review form:

| Field | What it records |
|---|---|
| Verdict | Accept or reject, as you would a PR |
| Correctness, Maintainability, Test quality | 1-5, each with anchors for 1, 3 and 5 shown under the buttons |
| Failure mode | One of: no failure, missed requirement, wrong behaviour, incomplete, broke existing code, tests weakened, ignored instructions, overreach, environment, grader overreach, other |
| Tags | Any other failure modes that also apply |
| Notes | Free text |

**Compare** opens a second trial of the same task next to the first, so you can choose "Prefer A", "Prefer B" or
"Tie" with a reason. **Ask the model** has a model propose a review from the prompt, the test results, the steps and
the diff, through the effort gate and recorded in usage. The proposal fills the form, marked with its source, and is
saved as that model's review. Saving the form always records a human review under your name.

Everything is stored next to the run's evidence, in two append-only files: `reviews.jsonl` and `preferences.jsonl`.
Nothing changes a trial's own files. `gdw eval run` now also saves the exact prompt each trial saw
(`trial-N.prompt.md`); older runs fall back to the suite's `prompt.md`.

```bash
gdw review export evals/runs/<run> [--out data.jsonl]   # the labelled dataset
gdw review prereview evals/runs/<run> --model <model>  # a model review for every trial without one
gdw review agreement evals/runs/<run>                  # how often it matches the human reviews
```

**The dataset** (`dataset.jsonl`, also from **Export dataset**) has one JSON object per line:

- `"type": "review"`: the latest human review per trial and reviewer, with the task prompt, the diff, whether the
  hidden tests passed, the verdict, scores, failure mode, tags and notes. Model reviews are never exported as labels.
- `"type": "preference"`: both trials' diffs and test results, the winner and the reason, plus `chosen` and
  `rejected` diffs when it isn't a tie (the usual shape for preference training).

**Agreement** pairs the latest human and the latest model review of each trial and reports:
- verdict agreement and Cohen's kappa
- the mean absolute score difference per dimension, and how often the scores are within 1
- failure-mode agreement
- the confusion counts

The page header shows the verdict agreement and kappa once any trial has both reviews. No agreement number is published
here yet: it needs human reviews of a real run first.

## ComfyPlug (ComfyUI generation)

ComfyPlug drives your own ComfyUI like an API. It ships inside the backend (`gamedevworkstation/comfyplug/`, with its
workflow templates) and is the agent's `comfyplug` tool:

| Action | What it makes | Notes |
|---|---|---|
| `check` | nothing | Is ComfyUI answering at the configured address; are comfy-cli and ffmpeg found |
| `image` | a PNG (Qwen Image 2.1) | `aspect`: `1:1 (Square)`, `9:16 (Portrait Widescreen)`, `16:9 (Widescreen)`, `21:9 (Ultrawide)`; `transparent` for an alpha PNG |
| `edit` | a PNG | `image` (an item id or a path) plus an instruction as `prompt`; keeps the input's size, capped near 1 MP |
| `model` | a GLB (Qwen reference image, then TRELLIS.2) | Run `ref_only` first and look at the reference; then rerun with `from_image` set to it |
| `sound` | a WAV (Stable Audio 3 medium) | `seconds`; `variants` N for N takes with seeds seed..seed+N-1; `trim` false keeps the raw clip |
| `workflow` | whatever the workflow outputs: images, video, audio, 3D | Any workflow JSON comfy-cli can run (a path in the session folder, or a bundled template name); `slots` sets node inputs as `{"<node id>.<input>": value}`, `exts` picks the outputs to keep |

`out` sets where the file goes in the session folder (for `workflow`, a folder). Without it, outputs go to the app's
media folder under `comfyplug/`. Every output becomes an item with its prompt and seed, and images come back to the
model so it can check them before using them. Prompts are used as written, so name no brands, franchises, films or shows;
describe the style instead.

ComfyUI runs one prompt at a time, so ComfyPlug runs one job at a time (a `batch` on another machine's ComfyUI submits everything up front, see below). Each job shows in Jobs and is
recorded in My usage at $0 (it runs on your own GPU). Stopping a turn stops the wait, but a job ComfyUI has
already started finishes on the server.

**Settings** (`[comfyplug]`): `enabled` (default on), `url` (empty means `$COMFY_URL`, else `http://127.0.0.1:8188`;
another machine is `http://<ip>:8188`), `cli_path` (empty means `$COMFY_CLI`, PATH or `~/.local/bin`) and
`timeout_s` (the longest a `workflow` job waits). It needs comfy-cli (`pip install comfy-cli`), plus ffmpeg for sound.
The models are the ones the templates name (Qwen Image 2.1, TRELLIS.2, Stable Audio 3 medium), installed in that ComfyUI.

**From a terminal**, `gdw comfyplug` is ComfyPlug's own CLI, pointed at your `[comfyplug]` settings unless `COMFY_URL`
or `COMFY_CLI` is set. It also has `batch` (a JSON list of jobs that skips outputs that already exist) and the sound
tools `loop`, `normalize` and `measure` (these need numpy).

**Batch queue mode.** With a remote ComfyUI (`COMFY_URL` or `[comfyplug].url` on another machine) `batch` submits
every pending item to the server first, then only polls and downloads, so a long batch keeps running while the
Mac sleeps. Progress is kept in `<batch>.state.json` next to the batch file and deleted when everything
finished. Run the same command again (or add `--resume`) to pick up after a sleep or a crash: finished files are
skipped and finished prompts are downloaded. `--queue` forces this mode, `--sequential` runs one item at a time
(the default for a local ComfyUI). A `model` item without `from_image` runs after the queue. The full command list is in
`backend/gamedevworkstation/comfyplug/README.md`, and `REMOTE_MAC.md` there covers a ComfyUI on another machine.

```bash
gdw comfyplug check
gdw comfyplug image --prompt "a brass gear on a dark table" --out art/gear.png --aspect "1:1 (Square)"
gdw comfyplug workflow my_video_workflow.json --out-dir clips --slot 6.text='"a red fox running"' --ext .mp4
```

### comfy-mcp (optional)

For generic ComfyUI work (any other workflow, video, model and node search, job control) the agent can use Comfy
Org's official `comfy-mcp` server. It is off by default. Install it yourself with `pip install comfy-mcp` (or have
`uvx`; GDW then runs `uvx comfy-mcp`), then set `enabled = true` under `[comfy_mcp]` in your config and restart. It
appears as the `comfy` server in Skills & MCP and reuses ComfyPlug's ComfyUI address (`COMFYUI_URL`) unless
`[comfy_mcp].url` is set. `GET /api/mcp/comfy/status` says whether it is installed and what command it would run;
nothing is launched to find out.

comfy-mcp is AGPL-3.0-or-later (or commercial), so GDW doesn't bundle or copy it; it only starts the copy on your Mac.
It has no setting to switch off paid or risky tools, so the tool policy denies `partner_generate` (paid partner
nodes), `download_model`, `launch_comfyui`, `stop_comfyui`, the billing reports and the tools that send data to
Comfy Org, for the main and Claude Code agents. To allow one, put the agent's deny list without it in your own tool
policy. Keep using ComfyPlug for batches, sprites, sound finishing, 3D and usage tracking.

## Building the app

```bash
make app        # → dist/GameDevWorkstation.app and dist/GameDevWorkstation.dmg (ad-hoc signed)
make app-test   # builds, launches, checks health + providers + one claude.fast message, quits
```

`make app` (same as `./scripts/build_mac.sh`) does three things:

1. builds the UI
2. freezes the backend with PyInstaller (arm64, onedir)
3. runs `tauri build --target aarch64-apple-darwin`

The frozen backend ships inside the app at `Contents/Resources/backend/`. At launch the app
picks a random free port and a random token, starts the backend, and shows a loading screen
until `/health` answers. Quitting sends the backend SIGTERM. Commands, Codex CLI runs, terminal
tabs and MCP stdio servers run in their own process groups, so the backend keeps a list of them
and ends each group itself (SIGTERM, 1.5 s, then SIGKILL), well inside the 12 s after which the
shell kills whatever is left in the backend's own group. If the app crashes, the backend notices
its parent is gone and shuts down the same way; if that hangs, it ends the children and exits
after 10 s.

The app is signed ad-hoc (`codesign --force --deep --sign -`), so it opens on this Mac
without notarization. The first launch may still need a right-click → Open.

`make app-test` needs a working Anthropic key for the message step. It prints a pass/fail line
per check and a final `RESULT:`. The quit check records every process the backend started (its
process tree plus the groups those processes lead) before quitting and fails if any survive.

## Versions & updates

**One version number.** [`VERSION`](../VERSION) holds it (semver). `scripts/version.py` copies it into
`pyproject.toml`, `uv.lock`, `backend/gamedevworkstation/__init__.py`, `frontend/package.json` and its lock
file, `src-tauri/tauri.conf.json`, `Cargo.toml` and `Cargo.lock`:

```bash
make version                                  # show it
uv run python scripts/version.py bump minor   # or patch / major / set 1.2.3 / check
```

The running version, its git commit and its build time are in **Settings → About & updates**,
in `/health` and in `/api/state`. App builds stamp them into `backend/gamedevworkstation/_build_info.json`.

**See changes live.** `make live` opens the real desktop window from this checkout. The Vite dev
server hot-reloads the UI, so UI edits appear in the window as you save. The shell starts the
backend with `uv run gamedevworkstation` from the repo, so backend edits apply after you restart
`make live`. It needs Rust, and the first run compiles the shell, which takes a few minutes. In
a browser, `make backend` + `make ui` still work too.

**Ship a version: `make release`.** After you approve a change, the developer agent (or you)
runs:

```bash
make release                         # 0.1.0 -> 0.1.1
make release BUMP=minor              # or BUMP=major, or VERSION=1.0.0
make release NOTES="Faster startup"  # or NOTES_FILE=notes.md; default: commits since the last tag
```

It refuses to run with uncommitted changes. Then it:

1. bumps the version and commits `Release vX.Y.Z`
2. builds the app into `build/release-X.Y.Z/`, never over the app you're running
3. checks the signature and version
4. copies it to the updates folder
5. writes `release.json`, and writes `latest.json` last
6. tags `vX.Y.Z` and prunes old versions

If the build fails, the release commit stays untagged. Fix the build and run
`make release VERSION=X.Y.Z` again.

**The updates folder** is `~/GameDevWorkstationUpdates`. Change it with `[updates] dir` in `config.toml`.

```
~/GameDevWorkstationUpdates/
  latest.json                 # newest release; written atomically, after the app is fully copied
  0.1.1/GameDevWorkstation.app
  0.1.1/release.json          # {version, built_at, git_commit, notes}
  .previous/GameDevWorkstation-0.1.0.app   # the version you replaced, for rollback
  installed.json              # every app bundle that has run: {installs: {path: {version, at}}}
```

`keep = 3` versions stay. Pruning never removes the newest version, or the version of any app
bundle listed in `installed.json` that still exists (plus `/Applications/GameDevWorkstation.app`). Each app
records its own path when it starts, so a test build launched from `dist/` can't hide the version
in `/Applications`; entries whose bundle was deleted are ignored. Writes are atomic and use a
short lock file, so two apps starting at once can't corrupt it. The old single-record format is
read and converted on the next write.

**How the app finds out.** Every 30 seconds (`check_interval_s`) the backend stats
`latest.json`, and it only reads the file when it changed, so idle cost is close to zero. When
there's a newer version you get:

- a macOS notification (once per version)
- a toast
- a one-line **Update vX.Y.Z ready · Install** banner above the sidebar footer. When the running
  copy can't install updates (running from source), it reads **Update vX.Y.Z available · What's
  new** and the dialog shows the notes and why there's nothing to install
  (`install_supported` in the update state)

The banner also comes back after a reload or relaunch. **Settings → About & updates** has
**Check now**, the release history with notes and a button to reveal the folder in Finder.

**Install & restart.** Click the banner and then **Install & restart**:

1. The backend checks the new bundle: version, identifier and `codesign --verify --deep --strict`.
2. It copies the bundle next to the running app.
3. It starts a small helper outside the app's process group, then answers the UI, which shows
   "Restarting…".
4. The helper asks GameDevWorkstation to quit. If it's still running after 30 s, it stops it.
5. The helper moves the current app to `~/GameDevWorkstationUpdates/.previous/` and puts the new one in
   its place. Then it clears quarantine attributes and opens it.

If the new version is missing or doesn't start, the helper puts the old app back and reopens
it. The log is `~/Library/Logs/GameDevWorkstation/update.log`.

**Roll back to previous** (same page) swaps in the kept version the same way. Rolling back
again goes forward. Install only works in the built app; when you run from source, the page
says so.

**First install.** An app built before this feature can't update itself. Install once by
hand, then updates arrive in-app:

```bash
make release
make install APP=~/GameDevWorkstationUpdates/<version>/GameDevWorkstation.app   # quit GameDevWorkstation first
```

`make install` with no `APP` installs `dist/GameDevWorkstation.app` from `make app`.

<!-- rename:keep-start -->
## Upgrading from Workspace 0.4

GameDevWorkstation is the app that was called Workspace up to 0.4. It has a new name and bundle
id (`dev.local.gamedevworkstation`), so it installs next to `Workspace.app` instead of replacing
it, and the in-app updater of 0.4 can't offer it. Install it once by hand, with Workspace quit:

```bash
make app && make install      # dist/GameDevWorkstation.app -> /Applications
```

On its first start it brings everything over. Nothing of the old app is changed or deleted, so
Workspace 0.4 keeps working with its own data:

- **Data.** `~/Library/Application Support/Workspace/` is copied to
  `~/Library/Application Support/GameDevWorkstation/` (settings, database, media, transcripts),
  unless the new folder already holds a database. Paths into the old folder are updated in the
  copy. Logs now go to `~/Library/Logs/GameDevWorkstation/`.
- **API keys and MCP secrets.** Each is read from Keychain service `Workspace` the first time
  it's needed and copied to service `GameDevWorkstation`. macOS may ask once per key whether
  GameDevWorkstation may use it: choose **Always Allow**. A key you delete in the new app stays
  deleted there.
- **Projects.** A project's `.workspace/` folder is renamed to `.gamedevworkstation/` the first
  time you use the project (the log says so). Hook trust carries over. If the folder is tracked in
  git, commit the rename.
- **Updates folder.** If `~/GameDevWorkstationUpdates` doesn't exist yet, the releases in
  `~/WorkspaceUpdates` are copied there in the background. New releases go to the new folder.
- **Subagent worktrees.** Worktrees still open in 0.4 aren't moved (a copied git worktree
  breaks): they stay in the old data folder, and their `workspace/<unit>` branches stay in your
  repositories. New units use `gdw/<unit>`. Merge or discard pending units in Workspace 0.4
  before switching, or merge those branches by hand.
- **For development.** Environment variables `WORKSPACE_*` are now `GDW_*` (for example
  `GDW_FAKE_PROVIDERS`, `GDW_KEY_<PROVIDER>_<PROFILE>`, `GDW_HOME`), the Python package is
  `gamedevworkstation`, and the dev command is `uv run gamedevworkstation` (or `uv run gdw`).
  Skills marked `runtime: workspace` still count as native.

When you are happy with GameDevWorkstation, remove `/Applications/Workspace.app` yourself. The
old data folder, `~/WorkspaceUpdates` and the Keychain entries of service `Workspace` stay until
you delete them.
<!-- rename:keep-end -->

## Testing

```bash
make test         # backend tests + UI typecheck; no network
make test-live    # real API smoke tests, skipped per provider when its key is missing
```

The unit tests use recorded fixtures for adapter translation (tool calls, media, usage, effort
parameters). They also cover:

- above-high effort rejected without a token
- auth states, including that models of a failed provider never show as online
- the item index: tabs, provider filter, session groups and scoped search
- the delegation test: three independent units in parallel, routed per the table, separate
  worktrees for code units, stats written
- MCP with a real stdio server
- session management (`tests/test_sessions_mgmt.py`):
  - migrating an old database keeps its data and backfills the search index
  - groups, bulk actions, Trash (restore, purge, auto-purge by age), archive views
  - duplicate and fork (resume ids not copied), unread state, title and message search
  - auto-titles: `claude.fast` at low effort through the adapter, usage recorded, a failing
    provider never fails the turn
- the Skills & MCP assistant: creating a skill, refusing to overwrite one, approval before
  adding an MCP server (declining adds nothing), the effort gate, installing from a URL
- scheduled tasks (Schedule) and Settings
- the task board (`tests/test_task_board.py`): codes handed out in order and never reused,
  also from two connections at once; code parsing; the tools, with subtask ops all or nothing,
  Plan only mode and subagents; search filters including due dates; events; the REST API
- the Codex CLI harness against a fake `codex` binary, and the Agent SDK harness with a
  stubbed `query`
- updates: version order, `latest.json` detection (announced once, half-written files ignored),
  install refused from source, and the swap helper against a fake signed bundle. The swap test
  covers install, a failed launch that restores the old app, and rollback. `version.py`
  bumping every file is tested too.
- the prompt improver (`tests/test_pi_eval.py`): the corpus schema (24/24 split, unique ids, topics from
  the question bank), the regression gates (vague ask-rate at least 0.80, clear false-asks at most 0.10, at
  most 2 calls and 3 cards per prompt, mean clear overhead at most 2,500 estimated tokens) and every
  bypass reason code. These run on a scripted fake model, so they test orchestration only; the one
  measured real-model run is in "Prompt improver" above.
- CI failure triage:
  - `tests/test_triage_rules.py`: each rule and log format, precedence, NUnit limits, slow-regex
    inputs, and the Markdown escaping, so a log can't add mentions or links to a PR comment.
  - `tests/test_triage_fixtures.py`: accuracy against the labelled logs.
  - `tests/test_ci_triage.py`: the CLI, the route, and the model fallback with a fake provider,
    including the effort gate.
  - `tests/test_triage_workflow.py`: the workflow's trigger and permissions, and that it never
    checks out pull-request code.
  - record/replay (`tests/test_replay_*.py`): golden archive parsing, checkpoint comparison with
    deterministic vectors, ffmpeg argv/ranges, request validation, permissions, route/job fakes,
    install modified-file refusal, media/gallery deduplication, L3 stale/forged/unscoped evidence
    rejection. None of it launches Unity.

## Where things live

| What | Where |
|---|---|
| Config | `~/Library/Application Support/GameDevWorkstation/config.toml` |
| Database (SQLite + FTS5 for items and message text), media, subagent transcripts, worktrees | `~/Library/Application Support/GameDevWorkstation/` |
| Logs | `~/Library/Logs/GameDevWorkstation/` (`backend.log`, `backend-stdout.log` + 3 previous, `update.log` for installs) |
| App versions (`make release`) | `~/GameDevWorkstationUpdates/` |
| API keys | macOS Keychain, service `GameDevWorkstation` |
| Running backend's port/token (owner-only, removed on quit) | `~/Library/Application Support/GameDevWorkstation/runtime.json` |

The data and log folders are owner-only (0700) and the database, config, `runtime.json` and logs
0600; the backend sets this at startup. The app passes the backend its token as one line on its stdin,
not on the command line or in the environment: any program you run can read another program's command line and
starting environment, so neither is a place for a secret. Agents in the sandbox can't read `runtime.json`.

## Notes and differences from the original spec

- **No Codex API models anymore.** OpenAI has retired its `*-codex` API models
  (`gpt-5.3-codex`, the last one, shuts down 2027-04-01), and Codex now runs on the GPT-6 family.
  The `codex.*` tiers therefore map to GPT-6.1 Sol (`gpt-6.1-sol`, fast, standard and CLI),
  GPT-6.2 Sol (`gpt-6.2-sol`, deep), and GPT-6.1 Terra (`gpt-6.1-terra`, computer);
  GPT-6 Astra and GPT-6 Luna are in the catalog too. Change them in Settings → Models, which lists the OpenAI tiers with their models' real names.
- **No thinking.** The "lowest / no-thinking" effort level maps per model: Haiku 5.5 →
  `thinking: disabled`, Sonnet 5.5 → `between_tools`, Opus 5.5 → `low` (it can't turn thinking
  off), GPT-6.1 Sol / GPT-6.2 Sol → `low` (they reject `none`), Terra/Luna → `none`.
- **Codex CLI sandbox flag.** The CLI dropped `--full-auto`, so GameDevWorkstation uses
  `--sandbox workspace-write` (or `read-only` in Plan mode).
- **ElevenLabs defaults** are `eleven_v4` for speech and `scribe_v2` for transcription
  (`scribe_v1` is deprecated). Sound effects use `eleven_text_to_sound_v3` and music uses
  `music_v2_5`.
- **"Sidecar".** The PyInstaller onedir output is a folder, not a single file, so it is bundled
  as an app resource and started by the shell. It behaves like a Tauri sidecar.
- **Not yet run against live APIs.** Live calls and the Codex CLI resume path haven't been
  exercised. Everything was built in a sandbox without API keys, against recorded fixtures and
  each provider's current docs. `make test-live` and `make app-test` are the first runs against
  real APIs.

## Troubleshooting

- **"GameDevWorkstation's engine stopped"** — the backend exited. The screen shows its exit code, the end
  of `~/Library/Logs/GameDevWorkstation/backend-stdout.log` and **Restart**. The app notices at once (at
  startup and while running) instead of waiting or showing "Reconnecting…". That log starts fresh
  at every launch; the previous three are `backend-stdout.log.1` to `.3` (5 MB each at most).
- **A CLI tool isn't found from the app** — GUI apps don't inherit your shell's PATH. The
  backend reads PATH from `zsh -lic` at startup and adds `/opt/homebrew/bin`. Make sure the tool
  is on your login shell's PATH.
- **Microphone** — macOS asks the first time you press Record. To change it later, go to System
  Settings → Privacy & Security → Microphone.
- **Codex CLI harness shows "not installed"** — run `npm i -g @openai/codex`, then restart the app.
- **Claude Code (subscription) shows "not installed" or "Not logged in"** — Settings → Claude Code
  shows which `claude` it found (set **CLI path** if it's somewhere else) and the result of
  `claude auth status`. Log in with `claude auth login` in a terminal, then press **Retry** on the
  card. If a session stops working after a Claude Code update, the turn's log in Background tasks
  and the error card show the CLI's redacted message. Hook initialization failure ends the process
  with an error, without silently falling back. It was checked against Claude Code 2.1.308; after an
  update, compare the CLI's output with the captures in `tests/fixtures/claude_stream/`.
- **Trailer: "ffmpeg not found"** (exit code 3) — `brew install ffmpeg`, or set `TRAILER_FFMPEG` to the ffmpeg
  binary. `python3 skills/trailer-maker/scripts/trailer_edl.py doctor` shows what it found.
- **Trailer: the Recorder never starts** — the Editor was in batchmode (use the GUI editor), the project has compile
  errors, the Game view is hidden, or `com.unity.recorder` isn't installed. With the URP 2D Renderer only the Game
  view can be recorded (the template does that). No audio in takes: set Default Speaker Mode to Stereo; FMOD/Wwise
  audio isn't captured.
