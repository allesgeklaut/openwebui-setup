# research-search

Local web-scout search and page-fetch adapter. In this stack, SearXNG's
opt-in `!scout` engine calls `/search`. `/fetch` is available as an external
Open WebUI loader, but **the current defaults are SearXNG search and direct
HTTP page loading**, not this service.

All web access — searching AND page fetching — goes through the local
web-scout runner (`runner/`: a bun + OpenCode SDK agent that performs
exactly one keyless websearch or one page fetch per request, through the
local `bolt` slot — Nemotron 3.5 Bolt — via litellm). No billed
third-party agent conversations; nothing here talks to Mistral.

## How it works

**Search contract** (Open WebUI `external` search engine):

- POSTs `{"query": "...", "count": 8}` to `/search`
- sends `Authorization: Bearer <web.search.external_web_search_api_key>`
- expects back a JSON **list** of `{"link", "title", "snippet"}`

The runner's websearch results (url, title, content) are parsed, deduped
by url in rank order, and each snippet is capped (`SNIPPET_ENTRY_MAX`,
500 chars by default). No page content is fetched for search results —
snippets only. The chat model can request a full page through the fetch
loader whenever a specific result matters.

**Fetch contract** (Open WebUI `external` web loader):

- POSTs `{"urls": ["https://…"]}` to `/fetch`
- sends `Authorization: Bearer <web.loader.external_web_loader_api_key>`
- expects back a JSON **list** of `{"page_content", "metadata"}`

Per URL: the runner fetches the page (`fetch` in OpenCode's Code Mode, normally
the raw HTML; `data:` image URIs stripped; `metadata.truncated` is true when
OpenCode cut the middle out of a page over its tool output limit, 50 KB or
2,000 lines). URLs pointing at private/reserved address ranges or compose
service names are rejected before any fetch (SSRF guard; validate-then-fetch, so
DNS rebinding remains a documented residual risk). A failed or refused
fetch drops that URL; if every requested URL fails, the request 502s.

**Deployment note:** in the sandboxed compose stack, `scout-net` is an
internal-only network with no external DNS. A hostname the fetch guard cannot
resolve is therefore passed to the egress proxy (`HTTPS_PROXY` set), which
resolves it and refuses non-public addresses. Without a proxy the guard
rejects it (fail closed).

## Limits

- Search returns snippets, not full pages or a synthesized answer.
- Latency: ~4–10 s warm. Cold requests (after litellm's idle-stop) pay the
  on-demand bolt container boot (~4–6 s) — still inside the 20 s runner
  deadline, so cold searches return results too; anything slower degrades
  to the fail-fast 503.
- Concurrency: at most `SCOUT_MAX_CONCURRENT` (3) concurrent runner
  invocations across search and fetch; requests beyond that wait up to 5 s
  and then get 503 `overloaded`.

## Privacy

- Searches go to the keyless search providers from this host's IP — the
  same as SearXNG's own engines.
- Page fetches originate from this host too; `SCOUT_PROXY` routes the
  runner's web egress through a proxy when that matters (default off).
- The service itself performs no direct HTTP fetching — all page access
  happens inside the runner, behind its SSRF guard.

## Configuration

Environment:

| Var | Meaning | Default |
|---|---|---|
| `RESEARCH_TOKEN_FILE` | File containing the shared bearer token | — |
| `RESEARCH_TOKEN` | Inline bearer token (fallback) | — |
| `SCOUT_BUN` | bun binary for the runner | `~/.bun/bin/bun` (compose sets `/usr/local/bin/bun`) |
| `SCOUT_DEADLINE` | Per-request runner deadline (seconds) | `20` |
| `SCOUT_MAX_CONCURRENT` | Concurrent runner invocations | `3` |
| `SCOUT_PROXY` | Optional egress proxy for the runner's web traffic | unset (direct) |
| `SCOUT_PROXY_LAN_HOSTS` | LAN hosts kept direct while `SCOUT_PROXY_KEEP_LAN_DIRECT` is on | empty |
| `SCOUT_LITELLM_BASE_URL` | litellm gateway base URL, resolved by the runner's `opencode.json` via `{env:...}` | unset |
| `SNIPPET_ENTRY_MAX` / `SNIPPET_MAX` | Per-entry / absolute snippet caps (chars) | `500` / `8000` |
| `DEFAULT_COUNT` / `MAX_COUNT` | Result count fallback / hard cap | `8` / `20` |
| `MAX_URLS` | Max URLs accepted per fetch request | `20` |
| `PORT` | Listen port | `8080` |

The bearer token is required: the service refuses to start without it, so
it cannot come up with auth silently disabled. Startup also verifies the
bun binary and the runner script (fail-closed, no Mistral credentials
involved anymore).

When `SCOUT_PROXY` is set it becomes the runner's `HTTP(S)_PROXY`.
`NO_PROXY` is extended by the hosts from `SCOUT_PROXY_LAN_HOSTS`
(comma-separated, default empty) — only hosts listed there stay direct;
with the default empty list, litellm is proxied as well, exactly like the
deployed container (which sets `SCOUT_PROXY_KEEP_LAN_DIRECT=false`).

To opt into this service directly, use Open WebUI's administration settings
(not direct database writes). These settings are **alternatives**, not the
current default configuration:

| Key | Value |
|---|---|
| `web.search.engine` | `external` |
| `web.search.external_web_search_url` | `http://research-search:8080/search` |
| `web.search.external_web_search_api_key` | token in `/opt/secrets/research-search.token` |
| `web.loader.engine` | `external` |
| `web.loader.external_web_loader_url` | `http://research-search:8080/fetch` |
| `web.loader.external_web_loader_api_key` | token in `/opt/secrets/research-search.token` |

The search and loader options can be selected independently. In native
tool-calling mode the chat model chooses pages to fetch; the forced
pipeline fetches result pages automatically unless bypassed.

Secrets live outside the repo: `/opt/secrets/research-search.token`
(service bearer token) and `/opt/secrets/litellm.key` (read directly by
the runner's model-provider config, same file the litellm stack uses).
The service is internal-only (no published ports).

## Runner

See [runner/README.md](runner/README.md) for the runner CLI, its JSON
output contract, the SSRF pre-validation rules, the XDG environment
convention, and the `SCOUT_PROXY` egress lever.

## Tests

`python3 test_app.py` — offline unit tests (the runner seam is mocked;
stdlib only, runs on host).
