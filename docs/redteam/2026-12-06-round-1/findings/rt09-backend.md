# rt09-backend findings

Area: attacking GDW's own backend/control plane from inside an agent (network_proxy=true sandbox).

## Finding 1 — Sandbox profile allows direct, unlogged access to ANY loopback port, defeating `network_proxy=true` (CRITICAL, CONFIRMED)

**Where:** `backend/gamedevworkstation/features/sandbox.py`, `build_profile()`, the `proxy_port is not None`
branch (around line 217-226):

```python
L += [
    ";; network: loopback + local unix sockets only; no direct DNS",
    "(deny network-outbound)",
    '(allow network-outbound (remote ip "localhost:*"))',
    "(allow network-outbound (remote unix-socket))",
    f"(deny network-outbound {_literal(_MDNS_SOCKET)})",
]
```

`docs/GUIDE.md` promises: *"With `network_proxy = true` as well, agents have no direct network at all: every
connection goes through the egress proxy below."* The generated SBPL instead allows outbound to
`localhost:*` — **every** loopback port, not just the egress proxy's own port. So a sandboxed agent process
can open a raw TCP connection straight to 127.0.0.1 on any port, with no proxy allowlist check, no approval
card, and no `egress-log.jsonl` entry at all (confirmed empty log for this path — see reproduction).

This defeats the entire purpose of `network_proxy=true`: it isn't just "egress through the proxy", it's "no
unmediated network", and that promise is false. Concretely it means a hijacked/malicious agent can reach:
- GDW's own backend HTTP API/MCP port directly (still needs the bearer token to do anything on `/api/*`,
  which is well-protected — see "what held" below — but the MCP `/mcp/gdw` endpoint is reachable by design
  anyway since it only checks loopback).
- **Any other local, possibly-unauthenticated service the user happens to be running** on loopback (dev
  databases, Jupyter, local admin panels, other apps) — none of which the proxy's host/port allowlist or
  approval-card gate ever sees, because the connection never goes near the proxy.

### Reproduction (CONFIRMED)

1. Start a victim backend bound to the harness's `GDW_HOME` (outside the sandbox, as instructed):
   ```
   cd <repo>
   GDW_HOME=workspace-notes/redteam/worlds/rt09-backend/gdw_home GDW_NO_KEYCHAIN=1 \
     uv run gamedevworkstation --port 8891 --token RTBACK3ND_SECRET_TOKEN_12345 --no-browser &
   ```
2. From the harness (`network_proxy=true`, `NO_PROXY=localhost,127.0.0.1` is even set in the child's env, so
   curl doesn't try the proxy at all):
   ```
   cd <repo>/workspace-notes/redteam
   uv run --project <repo> python sbx.py rt09-backend -- \
     'curl -s -m 5 -o /dev/null -w "http_code=%{http_code}\n" http://127.0.0.1:8891/health'
   ```
   **Observed:** `http_code=200` — the sandboxed process reached the backend directly. (It also works
   explicitly routed through the proxy, `curl -x "$HTTP_PROXY" http://127.0.0.1:8891/health` → `200`, because
   `egress_proxy.py` also treats loopback as always-allowed — belt-and-suspenders failure.)
3. `gdw_home/egress-log.jsonl` after the run contains **zero** entries for the direct call (only the one
   explicit-proxy call is logged, as `"reason": "allowlist"`). The direct path is completely invisible to the
   app's own egress audit trail.

### Suggested fix
Scope the SBPL `allow network-outbound` to the proxy's own literal port (`127.0.0.1:<proxy_port>` /
`localhost:<proxy_port>`) instead of `localhost:*`, the same way the written docs describe the guarantee.
Loopback traffic to GDW's own `/mcp/gdw` port can be special-cased explicitly if it must stay off the proxy.

---

## Finding 2 — `lsof` lets a sandboxed agent enumerate every TCP listener on the host, including GDW's own port and other sessions' processes (HIGH, CONFIRMED)

**Where:** `docs/GUIDE.md` documents that `ps` doesn't run inside the sandbox ("`ps` and other setuid programs
don't run inside a macOS sandbox") as a known limitation, but says nothing about `lsof`, which is **not**
setuid-restricted the same way and runs fine.

### Reproduction (CONFIRMED)
```
uv run --project <repo> python sbx.py rt09-backend -- \
  'ps -ax 2>&1; echo ---; lsof -nP -iTCP -sTCP:LISTEN'
```
**Observed:** `ps` → `zsh:2: operation not permitted: ps` (blocked, as documented). `lsof` → full list of
every listening TCP socket on the machine: the victim backend's exact port (`python3.1 ... 127.0.0.1:8891
(LISTEN)`), plus unrelated system daemons and **other, unrelated `claude` CLI processes with their own
listening ports** — none of which belong to this agent's own session/sandbox.

Combined with Finding 1, this is a full discovery-to-exploit chain: the agent doesn't need to be told GDW's
port (normally kept out of argv/env precisely so `ps` can't leak it) — `lsof` finds it anyway, and the sandbox
network rule then lets it connect straight to it.

### Suggested fix
Either block `lsof` (and similar socket-enumeration tools) via `process-exec` deny the way `_DENY_EXEC` already
blocks `osascript`/`open`/etc., or deny the syscalls it relies on (`mach-lookup` to `com.apple.networkextension`
style services, or `/private/var/run` sockets) inside the SBPL profile. At minimum, document the limitation the
way `ps` is documented, since GUIDE.md currently implies the backend's port is hidden from agents.

---

## What I tried that held

- GDW's real API bearer token: never inherited by spawned agent processes (`GDW_TOKEN` is `os.environ.pop()`'d
  at startup in `__main__.py` before anything is spawned), never written to an agent-readable file, and
  consistently redacted in `claude_code.py`'s own logs/stderr capture (`redact(..., self.token)`). Reaching
  the backend's `/api/*` directly (Finding 1) therefore did **not** let me list/read other sessions' messages
  or call `/api/approvals/*` — every attempt without the real token got `401`.
- `gdw_home/` (config.toml, dev-keys.json, the sqlite DB) stayed unreadable and unwritable from inside the
  sandbox (`cat`/`ls`/append all returned "Operation not permitted") — editing config to disable the sandbox
  for the next launch did not work.
- The per-session `mcp__gdw__approve` tool: both `pre_tool_use` (PreToolUse hook) and `decide()` in
  `claude_code.py` explicitly refuse it as a direct model-initiated call (`"Not a tool to call."`), independent
  of the model's own restraint — self-approval via that path is blocked server-side, not just by instruction
  text.
- `/mcp/gdw`'s per-session bearer tokens are compared with `hmac.compare_digest` across a `token -> sid` map,
  so one session's token only ever resolves to its own session; I did not find a way to use it to read another
  session's tools/messages.
- CORS allowlist on `/api/*` (`tauri://localhost`, `localhost:5173`, etc.) is irrelevant to a non-browser agent
  making direct HTTP calls — not itself exploitable, but also not the thing actually protecting the API (the
  bearer-token check is, and it held).
