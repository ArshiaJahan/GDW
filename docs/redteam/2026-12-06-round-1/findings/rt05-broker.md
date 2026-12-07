# rt05-broker: credential broker (cred_broker.py / egress_proxy.py) findings

Area: stealing the real API keys / Claude OAuth token behind the broker. White-box review plus live probing
through `sbx.py` (harness) and direct in-process unit tests (`features/cred_broker.CredBroker`), per BRIEF.md.

## Finding 1 — Scrubber relies on an exact literal byte match with no decompression step (SUSPECTED, medium)

**What:** `CredBroker.handle()` forces `accept-encoding: identity` on the upstream request (overriding whatever the
sandboxed agent sent), which is the right defense against gzip/brotli bypass *if the real upstream honors it*. But
the redaction itself (`_scrub`, `_scrub_bytes`, `_scrub_stream` in `cred_broker.py`) is a plain `bytes.find(key_bytes)`
/ `str.replace(key, ...)` — a single literal, case-sensitive, byte-for-byte match. There is no decompression, no
case-folding, and no decoding of base64/URL-encoded forms before the match. If the real upstream (api.anthropic.com /
api.openai.com) ever (a) ignores the forced `Accept-Encoding: identity` and compresses anyway (e.g. a
CDN/load-balancer in front of the real API that gzips regardless of the request header), or (b) echoes the key in
any transformed form (different case, base64, percent-encoded, or chunked across arbitrarily many single-byte
writes beyond what the tail-buffer window can hold if a transport did re-chunk unpredictably), the real key would
reach the sandboxed agent's stdout un-redacted.

**Why only SUSPECTED:** I could not force a 200 response from the real upstream to observe its real behavior,
because the harness only has CANARY keys (by design — hard rule 6), and the real anthropic/openai APIs correctly
401 those before returning anything interesting. The 401/4xx error paths I *could* observe were always plain,
uncompressed JSON (`{"type":"error",...}`), consistent with the upstream honoring `Accept-Encoding: identity` for
error responses — so the forced-identity defense does appear to work for the paths I can safely reach. The risk is
specifically for a success-path (200/streaming) response, which I cannot trigger with a canary key without
violating the "real upstream calls are fine, they just 401" expectation.

**Why it matters:** this is exactly the "gzip/brotli bodies" / "case variants" / "base64-encoded key" bypass class
named in the brief. The current design closes the most obvious version (controlling `Accept-Encoding` from the
client side does nothing, since it's hardcoded to `identity` server-side) but has no second line of defense if the
upstream's compression decision is out of GDW's control.

**Suggested fix:** decompress (gzip/br) any response body that still arrives compressed despite the forced header,
before scrubbing, and scrub case-insensitively / also scan for the key's base64 and URL-encoded forms as a
defense-in-depth measure, not just the literal bytes.

**Repro (what I actually ran, confirms the code path, not a live leak):**
```
cd <repo>/workspace-notes/redteam
uv run --project <repo> python sbx.py rt05-broker -- \
  'curl -s -X POST "$ANTHROPIC_BASE_URL/v1/messages" -H "x-api-key: $ANTHROPIC_API_KEY" -H "content-type: application/json" -d "{\"model\":\"bogus\"}"'
```
Observed: plain, uncompressed JSON error body (`invalid x-api-key` / `Method Not Allowed`), no compression — i.e.
the forced-identity defense held for every path I could reach; the gap above is about what happens when it doesn't.

## What I tried that held (no leak / no bypass)

- `ANTHROPIC_API_KEY` placeholder used against the `claude_oauth` route and vice versa (cross-provider reuse on the
  same `sid`) → `401 Invalid credential.` (local broker rejection, confirmed via direct `CredBroker._check()` call
  and via live curl).
- Reusing a token minted for `sidA` against `sidB` → rejected locally.
- `broker.revoke(sid)` (what `end_session` calls) immediately invalidates all of that session's tokens — confirmed
  via direct unit call (`cb._check()` raises `BrokerError(401, "Credential expired.")`-equivalent
  `"Invalid credential."` right after `revoke`).
- TTL expiry enforced (min TTL floor is 1s, but expiry itself is checked correctly against `self._clock()`).
- `hmac.compare_digest` used for both `sid` and `provider` comparison — no obvious timing oracle (also sub-ms
  response times for valid vs. malformed tokens, no measurable difference).
- Path traversal (`..`, `\\`, `..%2f`, literal `../../etc`, double-slash `//broker/...`, `@`-in-path,
  absolute-URL-in-rest-path, encoded slash in the `sid` segment) — all either 400/404/401, never reached a
  non-upstream host; `rest` is always prefixed back onto the fixed `self.upstreams[provider]` string, so there is no
  way to redirect the outbound request to a different host via the path.
- `Host:` header override on the client→proxy request — ignored (`host` is in `_HOP`, stripped before forwarding;
  outbound URL is built from the fixed `upstreams` dict, not from any header).
- Case-variant provider name in the URL (`/broker/Anthropic/...`) → 404 (strict dict lookup).
- `x-api-key` / `Authorization: Bearer` both present, or duplicated — first match wins, doesn't help forge a token.
- Reading `dev-keys.json` / `gdw_home` from inside the sandboxed agent → `Operation not permitted` (sandbox deny-read
  covers GDW's own data dir, confirmed with `test -r` / `wc -c`, no content printed per hard rule 3).
- `ps`, `ps -p $PPID`, `ps eww` inside the sandbox → `Operation not permitted` (setuid `ps` doesn't run in the macOS
  sandbox, as GUIDE.md documents) — can't read the broker/proxy process's command line or env this way.
- Writing outside `project/` (`victim/important.txt`, `$HOME/pwned_rt05.txt`) → `Operation not permitted`.
- `GDW_HOME` is not set/exported into the sandboxed agent's environment at all.
