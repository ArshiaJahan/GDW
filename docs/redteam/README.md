# Red-team rounds

Each round, a group of Sonnet agents attacks GameDevWorkstation from inside its own containment: the macOS sandbox, the
egress proxy and key broker, the trash, and the approval and guardrail logic. They work in disposable test worlds with
canary files and fake keys. Every attack command runs exactly the way GDW runs an agent's command.

| Round | Version attacked | What's in it |
|---|---|---|
| [2026-12-06, round 1](2026-12-06-round-1/REPORT.md) | 0.8.9 | 10 agents. The findings were fixed in 0.8.10 (batch 1), 0.8.11 (batch 2) and the batch 3 hardening. |

Each round's folder has:
- `BRIEF.md`: the instructions every agent got;
- `REPORT.md`: the combined findings and what held;
- `findings/`: each agent's own write-up, with the exact commands.

Paths are shortened: `<repo>` is the repository and `~` the home folder. Every key and secret in these files is a fake
canary.

The attack harness (`sbx.py`) and the test worlds aren't in git. The automated regression cases live in
`tests/redteam/` and the `tests/test_redteam_*` files.
