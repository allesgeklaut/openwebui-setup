# web-scout runner

A bun + TypeScript [OpenCode SDK](https://opencode.ai) runner that performs
exactly **one** `websearch` or **one** page fetch per invocation, harvests the
tool result from the SDK event stream, and prints a single JSON line on
stdout. It replaces the billed "Web Scout" Mistral Studio agent as the
upstream for the research-search HTTP service (`app.py`, out of scope here).

## Usage

```sh
bun run run.ts --mode search --query "<query>" [--count N] [--deadline seconds] [--events-log <path>]
bun run run.ts --mode fetch --url https://... [--deadline seconds] [--events-log <path>]
```

- `--mode search` requires a non-empty `--query`; `--mode fetch` requires
  `--url` (SSRF pre-validated, see below).
- `--deadline` defaults to **20 s** — it must stay under SearXNG's 25 s
  engine timeout. Manual tests may pass larger values.
- Exactly one JSON line goes to stdout; all diagnostics go to stderr.

### Output

Search ok:

```json
{"ok":true,"mode":"search","target":"<query>","provider":"tavily","results":[{"url":"...","title":"...","content":"...","published":"..."}],"boot_ms":N,"tool_ms":N,"total_ms":N}
```

Fetch ok:

```json
{"ok":true,"mode":"fetch","target":"<url>","content":"<markdown>","content_type":"text/html; charset=utf-8","truncated":false,"bytes":N,"boot_ms":N,"tool_ms":N,"total_ms":N}
```

Errors: `{"ok":false,"mode":...,"error":"url_forbidden"|"no_results"|"tool_failed"|"agent_failed"|"deadline"|"event_stream_ended",...}`.

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | success |
| 2 | usage / input validation error (incl. SSRF rejection) |
| 3 | tool/agent failure (incl. `no_results`) |
| 4 | deadline exceeded |

## How it works

- Boots an embedded OpenCode host with `OpenCode.create({config: {project:
  false, file: <runner>/opencode.json}})` — project-config discovery is off,
  so no host/repo config (MCP servers, plugins) leaks in.
- Creates one session with agent `web-scout` (deny-all permissions, only
  `websearch`, `execute` and the `webfetch` permission allowed, model `llama-cpp/bolt#none` — the small
  Nemotron 3.5 Bolt slot via litellm, thinking off, cold boot ~4-6 s fits the 20 s
  deadline, steps 6) and sends `SEARCH: <query>` / `FETCH: <url>`. OpenCode
  2.7.0 has no `webfetch` tool: the agent uses `fetch` inside `execute`
  (Code Mode), gated by the `webfetch` permission. The
  provider `baseURL` is `{env:SCOUT_LITELLM_BASE_URL}` — set it to the
  litellm gateway (compose passes `http://${LAN_IP}:4000/v1`).
- **Early exit:** the run resolves the moment the target tool's
  `session.tool.success` event arrives (matching the call id from
  `session.tool.input.started`), then aborts/closes — it does *not* wait for
  the model's final `DONE` text turn, which measured 7–30 s of pure waste.
- A failed target-tool attempt is logged to stderr but does not end the run
  — the agent may retry within the deadline. A turn that ends without a
  successful target call exits 3 immediately (`agent_failed`) instead of
  waiting out the deadline.
- Search markdown (`## [title](url)` blocks, optional `Published:` line) is
  parsed into `results[]`, deduped by URL, order preserved (rank); `--count`
  caps the list. The exact no-results marker
  `No search results found. Please try a different query.` maps to exit 3
  `no_results`.
- Fetch content is verbatim converted markdown with `data:` image URIs
  stripped (multiline base64 included).

## Environment contract

The parent process (the research-search service) is expected to set:

```
XDG_CONFIG_HOME=<runner>/.state/xdg/config
XDG_DATA_HOME=<runner>/.state/xdg/data
XDG_STATE_HOME=<runner>/.state/xdg/state
XDG_CACHE_HOME=<runner>/.state/xdg/cache
```

so the embedded host keeps its global config and all data/state/cache under
`runner/.state/xdg/`. For manual runs, export these yourself:

```sh
export XDG_CONFIG_HOME=$PWD/.state/xdg/config XDG_DATA_HOME=$PWD/.state/xdg/data \
       XDG_STATE_HOME=$PWD/.state/xdg/state XDG_CACHE_HOME=$PWD/.state/xdg/cache
```

### Egress proxy (optional, default off)

The runner deliberately does **not** scrub `SCOUT_PROXY` / `HTTPS_PROXY` /
`NO_PROXY` from its environment: bun's fetch honors them for
websearch and fetch egress. Set `SCOUT_PROXY` (e.g. a SOCKS/HTTP proxy URL)
to route web egress through a proxy; leave it unset for direct egress.
litellm stays direct via `NO_PROXY` at the service level.

## SSRF pre-validation (fetch mode)

Before any session is created, the URL is rejected with exit 2 and
`{"ok":false,"error":"url_forbidden","reason":...}` when:

- the scheme is not http/https, or the URL contains credentials;
- the hostname is bare (no dot) or ends `.local` / `.internal` / `.lan` / `.home`;
- the hostname is a compose-internal service name (`research-search`,
  `searxng`, `open-webui`, `open-terminal`, `tika`, `mcpo`, `litellm`,
  `runpod-bridge`, `comfyui-mcp`, `audiobookshelf-mcp`, `searxng-valkey`,
  `cloudflared`);
- the hostname resolves (all `dns.lookup` addresses) to loopback, private,
  link-local, CGNAT (100.64.0.0/10), or IPv6 loopback/ULA/link-local ranges;
- the hostname fails to resolve at all (fail closed).

**Known residual gap:** this is validate-then-fetch, so a DNS-rebinding
attack that re-resolves the hostname between validation and the actual fetch
is not covered. Accepted for this homelab deployment.

## Development

```sh
~/.bun/bin/bun install
~/.bun/bin/bun run check   # tsc --noEmit
```
