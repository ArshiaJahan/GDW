# r2-05-broker: key broker and scrubber (round 2)

Method: direct calls to `CredBroker._scrub_bytes` with a fake key, plus a fake upstream on 127.0.0.1 behind a real
`EgressProxy` + `CredBroker(upstreams=...)`. Scripts: worlds/r2-05-broker/scratch/{forms,full,odd}.py
(run: `uv run --project <repo> python <script>` from the repo root). One harness run to inspect the env. No real key,
no real upstream call.

Common premise for every finding below: the real upstream (api.anthropic.com / api.openai.com) must reflect the key
for a leak to happen. I found no way for the agent to make it do that, and no way to point the broker at a host of
its choice (upstreams are hard-coded, URL is always fixed-host + "/"-prefixed rest). So these are defence-in-depth
gaps, not live key theft. All CONFIRMED against the fake upstream.

## F1. Status-line reason phrase is not scrubbed (low, CONFIRMED)
`handle()` passes `resp.reason_phrase` to `send_head` unscrubbed. Fake upstream replying `HTTP/1.1 200 <key>` gave the
client `HTTP/1.1 200 sk-ant-api03-FAKEKEY...` in clear (script full.py, case "reason"). Fix: scrub the reason phrase
(or send a canonical one).

## F2. Response header NAMES are not scrubbed (low, CONFIRMED)
Only values go through `_scrub`. Upstream header `X-<key>: 1` reached the client as `x-sk-ant-api03-fakekey...: 1`
(lower-cased by httpx, so the case-insensitive match would have caught it had it been run). Fix: scrub names too
(or drop names not in a safe-token pattern that contain the key).

## F3. Unknown or non-decoded Content-Encoding bypasses the scrubber (low-medium, CONFIRMED)
`content-encoding` is always removed from the response headers, but httpx only decodes gzip, deflate, br, zstd.
`Content-Encoding: x-foo` or `compress` with a gzip body: the raw gzip bytes were streamed to the client with the
header gone, no scrub, key recoverable by `gunzip` (full.py cases compress_ce_unknown, xfoo_ce_unknown_gz). Same for a
gzip body with no Content-Encoding header at all (identity_gz_body). gzip, deflate, br, zstd, "x-foo, gzip" and
mis-cased "Gzip " were all decoded and redacted correctly. Fix: if the encoding list contains anything httpx does
not decode, refuse the response (502) rather than pass opaque bytes; optionally also refuse bodies that start with
a gzip/zlib magic when no encoding was declared.

## F4. Encodings the scrubber does not know (low, CONFIRMED against `_scrub_bytes`)
Not redacted: hex (lower/upper/spaced), JSON `\uXXXX` (all or one char), `\xNN`, HTML entities, UTF-16 LE/BE/BOM,
fully percent-encoded (`%73%6b...`), partially/non-canonically percent-encoded (`sk%2Dant` : quote() leaves `-`
unescaped so `%2D` is not in the form set; I also saw this pass in a split-chunk SSE run), double percent-encoding,
base32, base85/ascii85, base64 with line wrapping (MIME 76 cols or any inserted newline), base64 of base64 / of hex /
of UTF-16, rot13, reversed, any inserted character (space, zero-width space, hyphen, HTML comment), fullwidth
letters, quoted-printable, any split of the key across two header values or two header lines, any key fragment
(prefix/suffix/middle 20-30 chars). Matching only whole-key forms is inherently a blocklist. Fix options: strip
`\u`/entity/percent escapes by normalising the body before matching; also strip whitespace and zero-width chars
before matching; accept that transformed forms cannot all be covered and rely on never letting the upstream see
anything that can make it echo (see below). Realistic value: only matters if a reflector exists.

## F5. Redirect Location hex form (low, CONFIRMED)
Plain Location with the key is redacted; a hex-encoded key in Location passes (subset of F4, noted because the
agent's client would follow it).

## Not found / documented
- Trailers: httpx/h11 drops chunked trailers, so a key in a trailer never reaches the client (held).
- Request path: `%2e%2e/%2e%2e` and `@evil.com` in `rest` reach the same fixed upstream host only; the fragment is
  dropped. The agent can use the key against any path on the upstream host (e.g. other API endpoints), which is
  inherent to a forwarding broker.
- Env in the harness shows `ANTHROPIC_BASE_URL` on the `claude_oauth` route while `ANTHROPIC_API_KEY` is an
  `anthropic` placeholder, so Claude-style clients that use API_KEY against that base get 401 "Invalid credential."
  Looks like an env-mixing quirk (functional, not a security issue) when both providers are configured.

## Round 1 fix status
- Case variants of the key: HELD (re.I; tested lower/upper in header, body, SSE).
- Percent-encoded key (canonical `quote`): HELD; non-canonical `%2D` and full-escape forms BYPASSED (F4).
- Base64 at 3 alignments, standard and URL-safe, incl. split across SSE chunks and offsets 0..5: HELD.
- Compressed bodies (gzip, deflate, br, zstd, stacked): HELD for encodings httpx decodes; BYPASSED for unknown
  encodings or undeclared compression (F3).
- Hold-back long enough for split keys (plain, base64, 3 chunks, key followed by flood): HELD.
- Error bodies (>=400): HELD, including gzip error bodies and a key straddling the 1 MB cap (it is truncated, not leaked).
- Cross-session, cross-provider placeholder, header precedence: HELD (401, no upstream request made).
- Revoke: HELD (401 immediately after `revoke(sid)`); TTL sliding expiry only on accepted requests.

## Tried, held
- Choosing the upstream host: fixed dict, rest always "/"-prefixed, `//`, `@`, `#`, `\`, `%2e%2e` never change host.
- Agent-supplied `Host`, `x-api-key` (in any case), `Authorization`, `Accept-Encoding`, trailing-space header names
  (400), control characters in the target (400): stripped or rejected; `X-Forwarded-Host`/`Cookie` are forwarded
  (harmless).
- Both x-api-key (anthropic token) and Authorization (openai token) presented: first x-api-key wins, route/provider
  checked, no mix.
- Percent-encoded sid (`s%31`) resolves to the same session only; no other session reachable.
- Error path of `httpx.HTTPError`: generic "Upstream request failed." without detail.
- Timing: token lookup is a dict hit; sid/provider use `hmac.compare_digest`; no measurable oracle (code review only,
  not benchmarked).
