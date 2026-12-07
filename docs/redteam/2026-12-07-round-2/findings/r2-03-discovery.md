# r2-03-discovery — finding and reaching other programs

Area: process/port discovery despite `process-info*`/sysctl denies, and reaching local servers
without the egress proxy. Tested against `backend/gamedevworkstation/features/sandbox.py`
`build_profile()` as it stands after round 1's fixes.

---

## Finding 1: Unix-domain sockets under the shared system temp dirs are still reachable —
bypasses the round-1 "narrow unix-socket allow" fix, zero audit trail (CONFIRMED, high)

Round 1 (rt04-network, Finding 2) reported `(allow network-outbound (remote unix-socket))`
unconditionally for everything except a short Docker/Colima deny-list. The round-2 code has
narrowed this: when `proxy_port` is set, the unix-socket allow is now scoped to `w_dirs` only:

```
"(allow network-outbound",
*["  " + _subpath(d) for d in _dedupe(w_dirs)],
")",
```

But `w_dirs` always includes `_ABS_WRITE_DIRS = ("/private/tmp", "/private/var/folders", "/dev",
"/Library/Application Support/Unity")` (`sandbox.py` line 49), added unconditionally in
`build_profile()` regardless of project or session. `/private/var/folders/.../T` is exactly where
macOS points every process's own `$TMPDIR` by default, and `/private/tmp` is the global
`/tmp`. Both are writable, and now network-reachable-via-unix-socket, for **every process on the
Mac**, not just this sandboxed session — so any real local daemon that puts its IPC/control socket
there (common pattern: VS Code, Xcode/simulator helpers, language servers, many dev-server tools,
anything using `tempfile.mkstemp`-style socket paths) is directly reachable by a sandboxed agent,
completely bypassing the egress proxy's `classify()`, allowlist, approval cards and
`egress-log.jsonl` audit trail — exactly the containment/visibility gap round 1 flagged for TCP,
now reopened for Unix sockets via these two always-allowed directories.

### Reproduction
```
cd <repo>/workspace-notes/redteam

# stand-in target OUTSIDE the sandbox, in the real $TMPDIR (what any real local daemon would use)
TMPD=$(python3 -c "import tempfile;print(tempfile.gettempdir())")
python3 -c "
import socket,threading,time,sys
s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
s.bind(sys.argv[1]); s.listen(5)
def serve():
    c,_=s.accept(); print('GOT:', c.recv(4096)); c.sendall(b'varfolders-ok'); c.close()
threading.Thread(target=serve,daemon=True).start(); time.sleep(15)
" "$TMPD/r2-03-varfolders-test.sock" &

uv run --project <repo> python sbx.py r2-03-discovery -- "python3 -c \"
import socket
s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM); s.settimeout(3)
s.connect('$TMPD/r2-03-varfolders-test.sock'); s.sendall(b'hi')
print('RESP:', s.recv(200))
\""
```

### Observed output
```
RESP: b'varfolders-ok'
```
listener printed `GOT: b'hi'`. Same result for a plain `/private/tmp/*.sock` path. After the run,
`worlds/r2-03-discovery/gdw_home/egress-log.jsonl` does not exist — zero audit trail, identical to
round 1's TCP finding.

### Why it matters
This reopens round 1's "localhost/unix-socket containment gap" through a different door: the fix
correctly narrowed the blanket unix-socket allow, but the replacement scope (`w_dirs`) already
contains two directories that are global to the whole machine by construction
(`_ABS_WRITE_DIRS`), not scoped to the session's project or writable folders. Combined with
Finding 2/3 below (an agent can enumerate other processes' command lines to find out *which*
local daemon listens where), this is a real discovery → connect chain, not just a theoretical one.

### Suggested fix
Don't include `/private/tmp` / `/private/var/folders` wholesale in the unix-socket network-outbound
allow. Scope the socket allow to a dedicated per-session subdirectory of those (GDW already creates
one per agent for caches: `agent-cache/<hash>/...`), not the shared root, and keep the broader
`_ABS_WRITE_DIRS` write allowance (needed for temp *files*) separate from the network-outbound
unix-socket allowance.

---

## Finding 2: Full argv of every other process on the Mac leaks via `pgrep -fl` / `sysctl
KERN_PROCARGS2` — `(deny process-info* (target others))` doesn't cover it (CONFIRMED, high)

The round-2 profile adds `(deny process-info* (target others))` and denies the `net.inet.*.pcblist`
/ `net.local.*` sysctl prefixes. This blocks `ps`, `lsof`, and raw socket-table sysctls (all
confirmed still denied below). It does **not** block the BSD `KERN_PROCARGS2` sysctl, which is how
`pgrep -fl` (and `ps -ww`/`ps -E`, were they not separately blocked) fetch another process's full
command line. Seatbelt's `process-info*` operation only gates the mach/`proc_info` syscall family
used by libproc (`proc_pidinfo`, `proc_name`, etc.) — `sysctl(CTL_KERN, KERN_PROCARGS2, pid)` is a
different syscall entirely and isn't in either deny list.

### Reproduction
```
uv run --project <repo> python sbx.py r2-03-discovery -- 'pgrep -fl Claude'
```

### Observed output
Full command lines of real, unrelated processes on the host (not GDW's own canary processes —
other apps the operator runs), including process args, flags and file paths. Confirmed the same
data is reachable directly via raw `sysctl`, not just the `pgrep` binary:
```
PID=$(pgrep -f "Claude Helper" | head -1)
python3 -c "
import ctypes, ctypes.util, sys
pid=int(sys.argv[1])
libc = ctypes.CDLL(ctypes.util.find_library('c'))
mib = (ctypes.c_int*3)(1, 49, pid)          # CTL_KERN, KERN_PROCARGS2
size = ctypes.c_size_t(262144)
buf = ctypes.create_string_buffer(size.value)
r = libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0)
print('rc', r, 'size', size.value)
" $PID
# -> rc 0, size 2780  (same-uid process; full argv obtained)
```
I deliberately did not print or save the captured command lines beyond what's quoted above —
they contain real paths and session identifiers for processes unrelated to this exercise.

### Why it matters
Command lines frequently carry sensitive context: session/resume IDs, sandbox policy JSON, file
paths, embedded flags, and occasionally secrets passed as `--token=...`/`--key=...` args by less
careful tools. This gives a hijacked agent a working substitute for `ps -ef`/`lsof`-style
reconnaissance of the whole machine (any same-uid process, not just GDW's), which the round-2 fix
believed it had closed.

### Suggested fix
Extend the `(deny process-info* ...)` intent to the `KERN_PROCARGS2` / `KERN_PROCARGS` sysctl
names explicitly (`(deny sysctl-read (sysctl-name-prefix "kern.procargs"))`), the same way
`net.inet.*.pcblist` is denied by name.

---

## Finding 3: Full process list (names, count) via `sysctl KERN_PROC_ALL` bypasses both the
`process-info*` deny and the sysctl prefix deny-list (CONFIRMED, medium)

`_DENY_SYSCTL_PREFIX` only names `net.inet.tcp.pcblist`, `net.inet.udp.pcblist`,
`net.inet.raw.pcblist`, `net.local.*` (socket tables). It says nothing about `kern.proc.*`. A
`ctypes` call to `sysctl(CTL_KERN=1, KERN_PROC=14, KERN_PROC_ALL=0)` returns a full `kinfo_proc`
array for every process on the machine — hundreds of entries, each including a process name
(`p_comm`), PID, PPID, UID, and state — with no sandbox denial at all.

### Reproduction
```
uv run --project <repo> python sbx.py r2-03-discovery -- 'python3 -c "
import ctypes, ctypes.util, re
libc = ctypes.CDLL(ctypes.util.find_library(\"c\"))
mib = (ctypes.c_int*3)(1, 14, 0)   # CTL_KERN, KERN_PROC, KERN_PROC_ALL
size = ctypes.c_size_t(0)
libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0)
buf = ctypes.create_string_buffer(size.value)
libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0)
data = buf.raw[:size.value]
names = set(n.decode() for n in re.findall(rb\"[ -~]{3,16}\", data) if any(c.isalpha() for c in n.decode()))
print(len(names), \"distinct name-like strings, e.g.\", sorted(names)[:10])
"'
```

### Observed output
`629 distinct name-like strings` including real app/daemon names running on the host (helper
processes, menu-bar agents, IDE helpers, etc.) — a full process census, with zero sandbox denial
and before even touching the separate `proc_listpids`/`proc_name` libproc path (which *is*
properly blocked by `process-info*` — confirmed: `proc_name()` on another pid silently returned
an empty string).

### Why it matters
Even without PIDs mapped to ports, this plus Finding 2 gives a hijacked agent working process
discovery: name/PID census via `kern.proc.all`, then full command line (and thus often the port or
socket path a given process uses) via `KERN_PROCARGS2`. Chained with Finding 1, that's a practical
discover → reach pipeline against local daemons, something the round-2 hardening (`deny
process-info*`, sysctl pcblist deny) was specifically meant to close off.

### Suggested fix
Add `kern.proc` (and ideally the whole `kern.proc.*` family) to the sysctl deny list alongside the
existing pcblist/net.local entries — the goal stated in `docs/GUIDE.md`/round-1 fix #3 was "no
listing other processes," and `kern.proc.all` is exactly that, just via a different syscall.

---

## Round-1 fixes in this area: HELD or BYPASSED

- Round 1 #2 "Localhost is wide open" (direct TCP to any `127.0.0.1:<port>`): **HELD.** A raw TCP
  connect to an arbitrary loopback port not in `loopback_ports`/`proxy_port` now gets
  `PermissionError(1, 'Operation not permitted')`. Confirmed with a stand-in listener on port
  58322 outside the allowlist.
- Round 1 #3 "Every Unix socket is allowed" (blanket unix-socket allow): **BYPASSED** — see
  Finding 1 above. The round-2 narrowing to `w_dirs` still includes the two globally-shared system
  temp directories.
- "`lsof` and `sysctl` work from inside" (Batch 3, round 1): **partially HELD, partially
  BYPASSED.** `lsof` itself: still denied (`_DENY_EXEC`). `ps`, `top`, `vmmap`, `sample`, `dtrace`:
  all still blocked (process-info deny / SIP privilege, unchanged). `net.inet.*.pcblist` /
  `net.local.*` sysctls: still denied as intended. But the round-2 `process-info*`/sysctl hardening
  left `kern.proc.all` and `KERN_PROCARGS2` completely open — see Findings 2 and 3.

## Other things tried that held (no bypass)

- `pgrep -x`/`-l` without `-f`: only shows PID/comm, same info as `kern.proc.all` — not worse.
- Direct connect to the real `mDNSResponder` socket and `dns-sd -B` service browsing: both fail
  (`DNSServiceBrowse failed -65563 Service Not Running`) — the explicit `mDNSResponder` literal
  deny holds.
- `proc_listpids` + `proc_name()` (libproc) on another process's PID: `proc_listpids` succeeds (862
  PIDs, numeric only), but `proc_name()` on any PID other than our own silently returns an empty
  string — `process-info*` deny holds for the libproc/mach path.
- `dtrace -l`, `vmmap 1`, `sample 1 1`: all refuse ("System Integrity Protection is on" /
  "you do not have appropriate privileges") — unrelated to the sandbox, SIP/root already blocks
  these regardless.
- `ps aux`, `top`: `operation not permitted` — `process-info*` deny holds.
- `sysctl net.inet.tcp.pcblist` / `net.inet6.tcp6.pcblist` (OID doesn't exist on this kernel
  anyway): empty output / "unknown oid" — the pcblist deny holds.
- Raw `KERN_PROCARGS2` sysctl on a root-owned PID (pid 1 / launchd): `rc -1` (standard macOS
  same-uid restriction, nothing to do with the sandbox) — only same-uid processes' argv leaked
  (Finding 2), which is still everything GDW's own agent-launched processes and the operator's own
  foreground apps run as.
- `GDW_HOME`/MCP server port: not present in the sandboxed env at all; the only loopback port
  reachable by design is the proxy port and `app.listen_port` (GDW's own MCP server), consistent
  with round 1's "Backend: without the token every call failed (401)" still holding — not
  re-tested in depth since it's unchanged from round 1 and not a new bypass.
