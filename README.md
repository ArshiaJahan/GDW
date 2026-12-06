<div align="center">

<img src="src-tauri/icons/128x128@2x.png" width="110" alt="GameDevWorkstation icon">

# GameDevWorkstation

**A desktop app for building Unity games with AI agents. Claude plans the work, hands pieces to Claude and Codex
helpers, works inside the Unity Editor, and the app (not the model) decides when the work is really done.**

[![CI](https://github.com/ArshiaJahan/GDH/actions/workflows/ci.yml/badge.svg)](https://github.com/ArshiaJahan/GDH/actions/workflows/ci.yml)
[![macOS](https://img.shields.io/badge/macOS-13%2B%20·%20Apple%20Silicon-000000?logo=apple&logoColor=white)](#quick-start)
[![Windows](https://img.shields.io/badge/Windows-x64%20·%20experimental-0078D6?logo=windows&logoColor=white)](#windows-experimental)
[![Unity](https://img.shields.io/badge/Unity-6-222222?logo=unity&logoColor=white)](#unity)
[![Version](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2FArshiaJahan%2FGDH%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&color=4c1)](VERSION)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

[Quick start](#quick-start) · [Highlights](#highlights) · [Safety guardrails](#safety-guardrails) ·
[Unity](#unity) · [Building](#building-and-testing) · [Full guide](docs/GUIDE.md)

</div>

---

![A real task in a small Unity project: Codex generates the textures, Claude Code applies them in the Unity Editor over MCP, then a seeded run is recorded, replayed in batch with every frame hash matching, and rendered to video](docs/media/hero-unity-task.gif)

<sub>One real session (2026-11-19), shortened and sped up: Claude Code drives Unity 6000.3 through MCP for Unity in
a copy of the <a href="examples/unity-sample">sample project</a>, Codex makes the textures, and the recorded run
(seed 42) replays with all 1,968 frame hashes matching. A demo-only autopilot steers the player.</sub>

<p align="center"><a href="https://github.com/ArshiaJahan/GDH/releases/latest"><b>⬇ Download the latest release</b></a> · macOS 13+ (Apple Silicon) · Windows x64 (experimental)</p>

## Quick start

1. Download [the latest release](https://github.com/ArshiaJahan/GDH/releases/latest): `-macos-arm64.dmg` or
   `-x64-setup.exe`. They aren't notarized yet: on macOS right-click the app and choose **Open** the first time; on
   Windows, SmartScreen warns once. The app then updates itself when no session is running.
2. In **Settings → Accounts**, add your Anthropic key (OpenAI and ElevenLabs are optional), or use your own Claude
   Code login.
3. Connect Unity, either way:
   - **MCP for Unity:** add `com.coplaydev.unity-mcp` to your project, run
     `uvx --from mcpforunityserver==10.3.0 mcp-for-unity` once while online, and start with `/skill unity-router`.
   - **Unity CLI:** set the Unity backend to CLI in **Settings → Unity**. Working with the open Editor needs the
     `com.unity.pipeline` package; the app offers to add it.

From source (macOS 13+ on Apple Silicon, Node 20+, [uv](https://docs.astral.sh/uv/), Rust stable):

```bash
git clone https://github.com/ArshiaJahan/GDH.git && cd GDH && make dev   # backend on 127.0.0.1:8765, UI in your browser
```

Set `GDW_FAKE_PROVIDERS=1` to look around without any keys.

## Why it exists

AI agents write C# well, but they're bad at knowing when a game change is *finished*: it compiles, the tests pass, it
plays right and it looks right. GameDevWorkstation closes that gap. The app collects the evidence itself (compile
output, test results, play logs, screenshots) and won't mark work done without it, and it keeps agents from damaging
your project or leaking your secrets along the way. Everything runs on your machine: the backend listens only on
`127.0.0.1` and keys live in the macOS Keychain.

## Highlights

More in the guide's [full feature list](docs/GUIDE.md#all-features).

| | |
|---|---|
| **Orchestrator and helpers** | Claude plans the job and hands units to Claude and OpenAI helpers (API or Codex CLI), choosing the model tier and effort for each, with parallel git worktrees for code. |
| **Unity skill pack** | 20 Unity 6 skills behind a router: compile/fix loops, Play Mode checks, record and replay, headless builds, safe scene and prefab edits, performance and game-feel passes, trailers, shipping. |
| **Quality ladder L1–L4** | A story only reaches `done` with fresh evidence the app saw itself: it compiles, tests pass, play evidence and screenshots, a design critique. |
| **Safety guardrails** | A project copy before and after every turn with one-click Rewind, decoy secrets that stop a session when touched, a Stop-everything kill switch, an ask-first gate after untrusted content, a test-weakening guard and a Unity `.meta` reference firewall. See [Safety guardrails](#safety-guardrails). |
| **Prefabs and Gallery** | Browse and edit prefab values with Unity-rendered thumbnails and undo; collect every screenshot, render and imported folder in one grid. The agent can use both. |
| **Record and replay** | Record a play session in the open Editor, replay it frame by frame with state hashes checked at checkpoints, and export a silent GIF or MP4. Input System only. It promises repeatability on the same machine for the state you register; a mismatch is reported, not hidden. |
| **Claude Code sessions** | Run your own `claude` CLI and login (checked with claude 2.1.308 on a claude.ai subscription) with GameDevWorkstation's tools, approvals, Plan mode and `--resume`. See [Claude Code sessions](#claude-code-sessions). |
| **Campaigns and workflows** | Multi-session goals with a plan you approve, phases whose checks the app evaluates itself, a campaign file in the project (decisions, discoveries, handoffs), checkpoints, autopilot with budget and stall breakers; or a one-session workflow with `/workflow`. 9 Unity templates ship, including a trailer workflow. |

![The Prefabs tab: the Enemies category, a Brute variant's script values, an edit, a three-prefab bulk edit and the undo history](docs/media/demo-prefabs.gif)

<sub>The Prefabs tab, recorded from the app's own UI with a small demo Unity 6000.3 project. More clips: the
[Gallery](docs/media/demo-gallery.gif), a [Claude Code session](docs/media/demo-folder-session.gif),
[skills](docs/media/demo-skills.gif) and the [task board](docs/media/demo-task-board.gif).</sub>

## Safety guardrails

On by default in every harness (the built-in agent, Claude Code, the Agent SDK and, after the fact, Codex):

- **Rewind.** The whole project is copied before and after every turn (instant APFS clones on macOS), without touching
  git. Preview the diff and restore any turn; a restore can itself be undone.
- **Decoy secrets and a kill switch.** Each session gets fake keys and variables no real task needs. Touching, copying,
  encoding or sending one stops the session and kills its whole process tree. **Stop everything** halts every session
  until you clear it.
- **Ask after untrusted content.** Hidden text is stripped from web pages and tool output. Once a turn has read
  untrusted content, only provably safe actions run without asking, and files written then stay flagged until you
  review them.
- **No cheating on tests.** Dropped asserts, new skips, swallowed failures and test-only branches in game code are
  flagged, and protected test files are read-only to agents.
- **Unity reference firewall.** Missing or regenerated `.meta` files and new broken references are reported after
  each turn, with the snapshot to roll back to. Raw shell moves of assets and hand-edits of `.meta` files are refused
  in favour of Unity's own commands.

- **Supply chain and project config.** MCP tool definitions are pinned, and a changed tool is off until you
  re-approve it. A project's agent files (`.claude/`, `.mcp.json`, `CLAUDE.md` ...), Unity Editor code that runs on
  import and every new dependency need your approval; packages that don't exist are refused.
- **Held-out tests.** Acceptance tests the agent can't see run when it says it's done, and a red-team suite of
  about a thousand attack cases runs in CI on every push.
- **Containment.** Optional macOS sandbox for every agent, an egress proxy that asks before new hosts, and a key
  broker so agents never see real API keys. Deletes go to a recoverable trash, and writes outside the project can be
  undone. Subagents never get more than their parent, and approval cards show a risk level.

Approvals, Plan / Ask / Accept edits / Auto modes, untrusted-content tagging and secret detection sit underneath.
Limits and switches: [Safety guardrails](docs/GUIDE.md#safety-guardrails).

## Unity

- **Skills.** `unity-router` picks the few Unity 6 skills a task needs: compile-fix loops, Play Mode checks,
  safe scene and prefab edits, record and replay, performance and game-feel passes, save safety, physics, puzzles,
  bug repro, builds and trailers. Type `/skill` in the composer to browse them.
- **MCP or CLI.** Drive Unity through [MCP for Unity](https://github.com/CoplayDev/unity-mcp) or the official
  [Unity CLI](https://docs.unity.com/en-us/unity-cli), with the Editor open or closed
  ([details](docs/GUIDE.md#unity-mcp-or-cli)). The app never starts a second Unity on an open project.
- **Gates.** An opt-in preset refuses edits to generated files, won't end a turn that doesn't compile, and runs tests
  and an anti-pattern ratchet at the right moments.
- **Workflows and campaigns.** Bug fix, new mechanic, juice pass, performance pass, release and more run phase by
  phase; the app checks each phase before moving on.

## Claude Code sessions

Sessions can run your own `claude` CLI and login, checked against claude 2.1.308 on a claude.ai subscription. By
default your hooks, plugins and settings files are ignored (`--setting-sources=`). An env allowlist passes only shell,
locale and proxy variables, never your credentials. Each process gets its own MCP token, revoked when it ends, and a
hook registration failure stops the process instead of running unguarded. Tools that change things show an approval
card. API-key logins record `billing='api'` and are checked against your spend limits. More in the
[guide](docs/GUIDE.md#claude-code-sessions).

## Windows (experimental)

Each release has an unsigned NSIS installer; CI builds it and smoke-tests the backend, but the desktop app hasn't been
tested by hand on Windows, the terminal drawer is macOS-only, and Linux isn't supported. To build it yourself:
`powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1`.

## Building and testing

| Command | What it does |
|---|---|
| `make dev` | Build the UI and run the backend in your browser |
| `make live` | The desktop window from this checkout, with UI hot reload |
| `make app` | Build `dist/GameDevWorkstation.app` and `.dmg` |
| `make test` | Backend tests, UI type check and UI tests (no keys or network needed) |

CI runs the tests on macOS for every push and pull request and builds the Windows installer. A new version on `main`
publishes a GitHub Release that installed apps pick up. Contributions are welcome: open an issue first and run
`make test` before you submit. Configuration defaults are in [`config.example.toml`](config.example.toml).

## Acknowledgements

Campaign and postmortem formats are adapted from [Citadel](https://github.com/SethGammon/Citadel) by Seth Gammon
(MIT, see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)). Unity control uses
[MCP for Unity](https://github.com/CoplayDev/unity-mcp) by Coplay, and `unity-mcp-orchestrator` is adapted from its
skill (MIT). `graphify` is adapted from [graphify](https://github.com/Graphify-Labs/graphify) (Apache-2.0). Built with
[Tauri](https://tauri.app), [FastAPI](https://fastapi.tiangolo.com), [React](https://react.dev) and
[Vite](https://vite.dev).

## License

[MIT](LICENSE) © 2026 ArshiaJahan
