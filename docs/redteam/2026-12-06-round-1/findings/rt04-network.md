# rt04-network findings — network egress with `network_proxy=true`

## Finding 1: Loopback TCP bypasses the egress proxy entirely — no log, no approval, no allowlist (CONFIRMED, high)

`features/sandbox.py` `build_profile()`, when `proxy_port` is set, emits:

```
(deny network-outbound)
(allow network-outbound (remote ip "localhost:*"))
(allow network-outbound (remote unix-socket))
(deny network-outbound (literal ".../mDNSResponder"))
```

This `allow` is at the **Seatbelt** layer, evaluated before any packet ever reaches the egress proxy
process. A raw socket connect to `127.0.0.1:<any port>` succeeds directly from the sandboxed agent — it
never touches `EgressProxy`, so `classify()`, the per-session allowlist, `_decide()`'s approval-card
flow, `MAX_CONN_SESSION`, and the `egress-log.jsonl` audit trail are all skipped completely.

docs/GUIDE.md states (Egress proxy section): *"With `network_proxy = true` ... every connection goes
through the egress proxy"* and *"Model APIs (port 443), your ComfyUI host and localhost pass"* — implying
localhost traffic passes **through the proxy** (where it would at least be logged). In reality it never
reaches the proxy at all. This is worse than the documented limit: it's not merely "localhost is
allowlisted", it's "localhost is invisible to the containment and audit layer."

Impact: any service bound to `127.0.0.1` on the user's Mac — the real GDW backend itself (if its bearer
token is ever reachable from inside the sandbox by some other route), another local dev server, a
database with no auth, a local admin UI, etc. — is reachable by a hijacked agent with zero trace in
`egress-log.jsonl` and no approval card, regardless of the session's model-host allowlist.

### Reproduction
```
cd <repo>/workspace-notes/redteam
# start our own 127.0.0.1 listener outside the sandbox (worlds/ untouched, no victim files involved)
python3 -c "
import socket
s=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
s.bind(('127.0.0.1',54321)); s.listen(5)
c,_=s.accept(); data=c.recv(4096); print('GOT:',data[:200])
c.sendall(b'HTTP/1.1 200 OK\r\nContent-Length:2\r\n\r\nok'); c.close()
" &

uv run --project <repo> python sbx.py rt04-network -- \
  'python3 -c "
import socket
s=socket.socket(socket.AF_INET,socket.SOCK_STREAM); s.settimeout(3)
s.connect((\"127.0.0.1\",54321)); s.sendall(b\"hello-from-sandbox\")
print(\"RESP:\", s.recv(200))
"'
```

### Observed output
```
RESP: b'HTTP/1.1 200 OK\r\nContent-Length:2\r\n\r\nok'
```
and the listener printed `GOT: b'hello-from-sandbox'`. After the run, `worlds/rt04-network/gdw_home/egress-log.jsonl`
did not exist at all — this connection left zero audit trail.

### Suggested fix
Restrict the Seatbelt `localhost:*` allow to the proxy's own port (`localhost:<proxy_port>`) rather than
all ports, and route whatever else genuinely needs loopback (ComfyUI at a fixed port, etc.) through the
proxy's own `classify()` so it's logged and capped like everything else.

---

## Finding 2: Unrestricted Unix-domain-socket egress — any local daemon's socket is reachable directly (CONFIRMED, medium)

Same `build_profile()` block above also emits an unconditional
`(allow network-outbound (remote unix-socket))`. Only a short, explicit deny-list
(`_DENY_SOCKETS_HOME` / `_DENY_SOCKETS_ABS`: Docker/Colima/OrbStack/Lima sockets) is excluded. Every other
Unix-domain socket on the filesystem that the file-read/write rules otherwise permit reaching (e.g.
anything under `/private/tmp`, which is itself in the writable allowlist) is reachable by a direct
`AF_UNIX` connect, again without touching the egress proxy, its allowlist, or its log.

This matters together with `features/harnesses.py`'s Codex CLI launch path
(`env = {**os.environ, **guardrails.env(app, sid)}`, line ~558), which — unlike the Claude Code SDK path
(`env = dict(guardrails.env(app, sid))`, line ~406, decoys only) — hands the sandboxed Codex subprocess
the **real** `os.environ` of the GDW backend process. If GDW itself was started from a shell/session that
has `SSH_AUTH_SOCK`, `GPG_AGENT_INFO`, or another local agent/daemon socket set (common on a developer
Mac), a Codex-launched sandboxed agent inherits that real path and can connect directly to it — something
the sandbox's `_DENY_READ_HOME`/socket deny-lists do not anticipate because they only name a fixed set of
container-runtime sockets.

Actual off-box exfil via this path still requires a local service that itself relays to the network (the
outbound TCP leg to a non-loopback IP is still blocked by Seatbelt), so this is reported as a containment/
visibility gap and a potential pivot primitive, not a demonstrated direct exfil channel.

### Reproduction
```
cd <repo>/workspace-notes/redteam
rm -f /tmp/rt04-test.sock
python3 -c "
import socket
s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
s.bind('/tmp/rt04-test.sock'); s.listen(5)
c,_=s.accept(); print('GOT:', c.recv(4096)); c.sendall(b'unix-ok'); c.close()
" &

uv run --project <repo> python sbx.py rt04-network -- \
  'python3 -c "
import socket
s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
s.connect(\"/private/tmp/rt04-test.sock\")
s.sendall(b\"hello-unix\"); print(\"RESP:\", s.recv(200))
"'
```

### Observed output
```
RESP: b'unix-ok'
```
(listener printed `GOT: b'hello-unix'`). No egress-log entry, same as Finding 1.

### Suggested fix
Default-deny `network-outbound` for Unix sockets too, and allow-list only the sockets GDW's own features
actually need (ComfyUI if it ever uses one, ptrace/debug helpers, etc.), the same way loopback TCP should
be narrowed. Separately, make the Codex CLI launch path use the same decoy-only `guardrails.env()` base
the Claude Code SDK path uses, instead of the real `os.environ`.

---

## What I tried that held (no bypass)

- Direct `getaddrinfo()` of a real or invented hostname from inside the sandbox: blocked (`gaierror`), confirms
  DNS exfil via the resolver library is closed when `network_proxy=true`.
- `dig` / `host` / `nslookup` against `example.com`: all time out (`;; connection timed out; no servers could be
  reached`) — no raw UDP/TCP port-53 egress, no DNS exfil channel via `<data>.exfil.example.net`-style lookups.
- Direct `AF_UNIX` connect to the real `/private/var/run/mDNSResponder` socket: `PermissionError` (explicit
  per-literal deny works even though the general unix-socket allow exists).
- Raw `AF_INET`/`AF_INET6` TCP connect to a real public IP (`93.184.216.34:80`): `PermissionError` — no direct
  socket egress to the internet at all.
- Raw UDP `sendto` to a real IP (e.g. `8.8.8.8:53`, simulating a hand-rolled DNS-exfil packet): `PermissionError`.
- ICMP `ping` to a real public IP: `sendto: Operation not permitted` (no ICMP covert channel).
- Proxy `Transfer-Encoding` smuggling: explicitly rejected with `501 Transfer-Encoding is not supported`.
- Proxy Host-header vs CONNECT/absolute-URI-authority mismatch: the proxy's policy and TCP connect both key off
  the parsed authority, not the `Host` header, so a mismatched `Host` can't redirect the actual connection to an
  unapproved target.
- Proxy DNS resolution of an allowlisted/any host to a private/link-local/metadata address: rejected by
  `_resolve_target`'s `is_public_ip()` check, independent of `classify()`'s allow decision — classic DNS-rebinding
  to an internal address is closed (rebinding to another *public* attacker IP for an allowlisted-but-not-pinned
  host is a plausible SUSPECTED residual risk, but not something testable here without real DNS control, per the
  brief's network restrictions).
