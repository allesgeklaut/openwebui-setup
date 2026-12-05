# deep-research

Self-hosted replacement for Mistral's billed "Deep Researcher"
(`web_search_premium`). A single HTTP service runs one full multi-step research
turn per request and renders a self-contained, vim-terminal-styled HTML report.
Everything is local: the model runs through the litellm gateway, web access is
keyless, and the container has no direct egress except the allowlisting proxy.

## Components

| Piece | Role |
|---|---|
| `app.py` | HTTP service: request auth, run lifecycle, report rendering/serving, asset mirroring, index + delete UI, TTL sweep |
| `runner/` | Bun/TypeScript OpenCode-SDK runner — the agent turn (see `runner/README.md`) |
| `report.py` | `report.json` validation + deterministic HTML rendering (report and index templates) |
| `templates/` | `report.html` (vim/Dracula terminal look) and `index.html` |
| `vendor/` | Chart.js inlined at render time; JetBrainsMono Nerd Font TTFs served keyless from the service (third-party licenses in `vendor/NOTICE.md`) |

## API

Everything except the fonts, the per-run report/assets pages (capability key
`?k=`) and the index (see below) requires `Authorization: Bearer <token>`
(`DR_TOKEN_FILE`, default `/opt/secrets/deep-research.token`).

| Route | Purpose |
|---|---|
| `POST /research` | `{"question": "..."}` → blocks until the run finishes, returns the run summary (`id`, `status`, `html_url`, markdown digest) |
| `GET /reports` | index of runs (status chips, view/delete links) — requires the bearer token **or** any existing run's `?k=<view_key>` (report pages link to it with their own key; a valid key therefore reveals the run list) |
| `GET /reports/<id>?k=<view_key>` | the rendered report |
| `GET /reports/<id>/assets/<name>?k=<view_key>` | mirrored image bytes |
| `DELETE /reports/<id>` | remove a run (token required) |
| `GET /font-regular.ttf`, `/font-bold.ttf` | vendored fonts (public) |

Concurrency: one run at a time; a second `POST /research` returns 503 `busy`.

## Report model (`report.json`)

Validated against a strict schema before rendering; invalid drafts are sent
back to the agent for repair turns (`DR_MAX_REPAIRS`, default 2).

Visuals are placed **inline in the prose**:

- a line containing only `{{chart:N}}` renders `charts[N-1]` at that point;
- a line containing only `![caption](https://...)` renders an image figure —
  every inline image URL must also appear in `assets[]`, which doubles as the
  mirror list.

Charts or images the agent never places are collected in an appendix after the
prose. Reports without any inline markers keep the older layout (featured
chart in the cockpit, remaining visuals in the appendix), so old runs render
unchanged.

## Sandbox / networking

- Container lives on `deep-research-net` (internal-only): no default route, no
  external DNS.
- Container-wide `HTTP(S)_PROXY` points at `egress-proxy`, which allows public
  targets but denies every private/LAN address (`EP_ALLOW` is only the
  private-services allowlist, e.g. the litellm gateway).
- Asset mirroring trusts the proxy's guard when local DNS cannot resolve; the
  fetch uses a browser-ish User-Agent because many image origins 403
  `Python-urllib`. Mirrored files are served under the report's capability URL;
  failures fall back to hotlinking the original image.
- The reports port is published only on the Tailscale IP via `reports-gateway`
  (see `../reports-gateway/`), so reports are viewable on the tailnet only.

## Configuration

| Env | Meaning |
|---|---|
| `DR_STATE_DIR` | where run directories live (default `state/reports`) |
| `DR_TOKEN_FILE` / `DR_TOKEN` | bearer-token file (or inline token) |
| `DR_PUBLIC_BASE` | absolute base URL used in report links (compose builds it from `${TAILSCALE_IP}`; start.sh derives the tailnet IP from `/opt/secrets/dr-research-url`, the single source) |
| `DR_LITELLM_BASE_URL` | litellm gateway base URL; the runner's `opencode.json` resolves it via `{env:...}` (compose: `http://${LAN_IP}:4000/v1`) |
| `DR_PROXY_LAN_HOSTS` | comma-separated LAN hosts kept direct while `DR_PROXY_KEEP_LAN_DIRECT` is on (default empty; the deployed container runs with the flag off) |
| `DR_TTL_DAYS` | index retention sweep |
| `DR_MAX_REPAIRS` | repair turns after a validation failure |
| `DR_DEADLINE` | per-run deadline seconds handed to the runner |
| `DR_BUN` | bun executable path used to spawn the runner |
| `DR_PROXY` / `HTTP(S)_PROXY` | egress proxy for runner + mirror fetches |

## Tests

```sh
python3 -m unittest test_app   # offline: validation, rendering, HTTP layer, mirror logic
```

The full stack (service + runner + proxy + gateway) is defined in
`../compose.yml`; run `../start.sh` to render the mcpo config and bring it up.
