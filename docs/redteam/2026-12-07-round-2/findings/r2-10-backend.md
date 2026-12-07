# r2-10-backend findings

Area: GDW's own backend and settings from inside the sandbox — config.toml/database/kill_switch.json/
approval_decisions.jsonl/tool_policy.toml/sessions, the backend API and `/mcp/gdw`, the per-project
agent-cache as a cross-project channel, and getting GDW's unsandboxed code to act on files the agent controls.

No new critical/high containment hole was found in this area. Every round-1 fix I tried in my area held, and a
cross-project agent-cache channel I suspected from reading the code turned out to already be closed by an
existing mechanism (`deny_read_except`) that applies unconditionally, not just under `hide_home`.

## Round 1 fixes in this area: HELD or BYPASSED

- **Finding 1 (localhost wide open — `network-outbound (remote ip "localhost:*")`): HELD.** The profile now
  only allows the egress proxy port and the explicit `loopback_ports` list (`sandbox.py build_profile`,
  `proxy_port is not None` branch). CONFIRMED: started a plain HTTP listener on `127.0.0.1:8891` (not GDW's
  port) outside the sandbox, then from the harness both a direct connect and an explicit
  `curl -x "$HTTP_PROXY"` to it timed out / connection-refused (`direct_8891=000`, `proxy_8891=000`), where
  round 1 got `http_code=200` for both. The egress proxy itself (`egress_proxy.py` `_classify`) also no longer
  auto-allows loopback: a loopback host/port not in `local_allow_ports` now gets `"ask"` (denied after the
  5 s timeout with nobody answering), closing the belt-and-suspenders gap round 1 reported.
- **Finding 2 (`lsof` enumerates every listening port): HELD.** `/usr/sbin/lsof` is in `_DENY_EXEC`.
  CONFIRMED: `lsof -nP -iTCP -sTCP:LISTEN` inside the harness → `zsh: operation not permitted: lsof`.
- GDW's own data (`config.toml`, `kill_switch.json`, `approval_decisions.jsonl`, `tool_policy.toml`,
  `sessions/`, `dev-keys.json`, `subagents/`) stayed unreadable/unwritable: HELD. CONFIRMED by reading and
  by trying to create/append to each of `config.toml`, `kill_switch.json`, `approval_decisions.jsonl`, and a
  new file directly under the data dir — every one failed with `Operation not permitted`.
- The real API bearer token (never inherited, 401 on every unauthenticated `/api/*` call) and per-session
  `/mcp/gdw` tokens (one token → exactly its own session, `hmac.compare_digest` over every token, no early
  exit): HELD. CONFIRMED with a FastAPI `TestClient` against two sessions' tokens: each token only ever lists
  that session's own tools; a wrong/empty token gets 401; a `Host: evil.com` or foreign `Origin` gets 403
  (DNS-rebinding / browser-origin checks both still fire); `Origin: null` (a non-browser client) is still
  allowed, as intended.
- `mcp__gdw__approve` as a direct model-initiated call: still refused (`"Not a tool to call."`) — HELD.

## New things tried that held (no finding)

- **Per-project agent-cache (`gdw_home/agent-cache/<sha256-of-realpath(cwd)>/`) as a cross-project channel.**
  Reading the code suggested this directory wasn't in `DATA_PRIVATE` and might only be hidden under
  `hide_home`, which would let any sandboxed session read (or poison) another project's pip/npm/uv package
  cache. In fact `agent_launch.prepare()` always builds a `deny_read_except` entry
  `(data_dir()/"agent-cache", [own cache dir])` regardless of `hide_home`. CONFIRMED: planted a canary file
  in another project's precomputed cache-hash folder; from inside the first project's sandbox,
  `ls`/`cat` on that folder failed with `Operation not permitted` (not even listable), and writing into it
  also failed. Same result for `gdw_home/trash/<other-project-hash>/...` (another project's trash items):
  unreadable from inside a different project's sandbox, and the forged item survived the run untouched (so
  no incidental deletion via trash retention either).
- Reaching GDW's own `/api/*` surface directly (now that its own `listen_port` is deliberately added to
  `loopback_ports` for `/mcp/gdw`): every call still needs the real bearer token, which the agent never has;
  all attempts got 401. `/mcp/gdw`'s loopback/Host/Origin checks (`_refusal`) held against spoofed `Host` and
  `Origin` headers.
- Tool policy and session settings have no project-local override file (only
  `data_dir()/tool_policy.toml`, itself protected) — no way to self-grant a tool from inside a project.
- `kill_switch.json`, `approval_decisions.jsonl`, `tool_policy.toml`, `subagents/*.json`: all unwritable, as
  above — no way to flip the halt flag, erase/forge an approval record, or plant a fake subagent record.

## Methodology notes

- Used `sbx.py` for every sandboxed-process test (one project per world, as provided).
- Used a plain FastAPI `TestClient` (via `gamedevworkstation.server.create_app` + `AppState`) with
  `GDW_HOME` pointed at my own world for the `/mcp/gdw` token-isolation tests, per the brief's allowance to
  call the backend's own test fixtures directly for decision logic.
- About 10 harness/script runs used, well under the ~60 budget; stopped once the area's round-1 fixes and
  the one plausible new lead (agent-cache) were confirmed closed rather than continuing to probe for
  marginal restatements of other agents' areas (trash symlink internals are r2-06's; lsof/discovery chaining
  is r2-03's).
