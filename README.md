# Open WebUI Self-Hosted Stack

A self-hosted AI chat interface with extended capabilities, powered by [Open WebUI](https://github.com/open-webui/open-webui) and additional services.

## Services Included

| Service | Description | Port |
|---------|-------------|------|
| **open-webui** | Main UI for AI conversations | 3001 |
| **open-terminal** | Persistent terminal with repo-managed OpenCode configuration | internal |
| **open-terminal-wife** | Separate terminal for a second account, with its own home and API key | internal |
| **mcpo** | MCP server gateway (Trilium, filesystem, deep-research, …) | internal |
| **searxng** | Privacy-respecting search engine | 8081 |
| **research-search** | Local web-scout agent search/fetch backend (OpenCode SDK runner) | internal |
| **tika** | Document extraction & preprocessing | internal |
| **phonon** | Text-to-speech on the CPU (Gradium Phonon 31M) | internal |
| **audiobookshelf-mcp** | Audiobookshelf podcast connector (authenticated MCP for Open WebUI) | internal |

Voice chat (speech and transcription) and RAG embeddings run locally on the CPU. Web search uses
SearXNG; page loading uses Open WebUI's default HTTP loader. RunPod is an optional
Compose profile, not part of the default deployment.

## Prerequisites

- Docker & Docker Compose installed
- Ollama running on your network (default: `http://<your-LAN-IP>:11434`)
- Cloudflare Access configured for OAuth/SSO (optional)

## Setup

### 1. Configure Environment

```bash
cp .env.example .env
# Set installation URLs, agent/library IDs and other non-secret values.
```

Use [`.env.example`](.env.example) for configuration fields. Keep actual
credentials under `/opt/secrets`, not in Git. Required mounts and external
networks are listed in `compose.yml`; this stack assumes the companion
LiteLLM, Trilium, Audiobookshelf and shared MCP services already exist.

`start.sh` reads `webui.env`, `trainlocks.env` and `trilium.token`
from `/opt/secrets`. Other services mount their own key/token files there.
The SearXNG signing secret is `/opt/secrets/searxng.secret` (mode `600`).

Browser origins are restricted via `CORS_ALLOW_ORIGIN`, set in the gitignored
`.env` (Compose interpolates it) for both HTTP CORS and Socket.IO — keep the
actual frontend origin out of the tracked files. Login/Cloudflare
authentication is unchanged. If adding another browser-facing OWUI address,
add its exact origin (scheme, host, port; no path) separated by `;` and
recreate `open-webui`; do not restore `*`.

### 2. Start Services

```bash
./start.sh
```

This script:
1. Renders `mcpo/template_config.json` to `/opt/secrets/mcpo-config.json`.
2. Starts the default Docker Compose services.

Run `./start.sh` again after template/environment changes. Use
`docker compose up -d` when the generated configuration is already current.
Do not print or commit the generated MCPO config: it contains credentials.

## Configuration

### Native tools and filters

The [extensions directory](openwebui-extensions/README.md) is mounted read-only
on Python's import path. Native Open WebUI entries contain small import adapters;
the implementation lives in Git. New installations need explicit registration.
Package updates need an `open-webui` restart; mount changes need recreation.

- [Chat Image Retrieval](openwebui-extensions/chat-images/README.md): retain the
  latest uploaded image set; retrieve older current-chat images after approval.
- [SearXNG Image Search](openwebui-extensions/searxng-images/README.md): inline
  images and source links from SearXNG's image category.

### MCP Servers (`mcpo/`)

The `mcpo` service connects to various Model Context Protocol servers. The configuration is generated from [`mcpo/template_config.json`](mcpo/template_config.json ) using your environment variables.

Direct package versions are pinned in [`mcpo/npm/package.json`](mcpo/npm/package.json)
and [`mcpo/requirements.txt`](mcpo/requirements.txt); transitive dependencies
are not fully locked. Dependabot checks the manifests and selected images.
MCPO uses a commit-tagged image, so image upgrades may need manual selection.

**Available MCP servers:**
- **filesystem**: Access to `/stacks` directory (mounted read-only)
- **trilium**: The pinned `triliumnext-mcp` package, with its token read by
  `start.sh` from `/opt/secrets/trilium.token`.
- **searxng**: Web search via the shared `mcp-searxng` stack — supergateway
  serves the pinned `mcp-searxng` package over Streamable HTTP on the
  `stacks-shared` docker network; mcpo proxies it remotely
  (`/opt/stacks/mcp-searxng`)
- **trainlocks**: Training log integration
- **deep-research**: Deep web research tool fronting the local
  `deep-research` service (self-hosted replacement for Mistral's billed
  "Deep Researcher" Studio agent). One tool, `deep_research(question)`: an
  OpenCode SDK runner does a full multi-step research turn — keyless web
  searches, page opens, report drafting — with the model served through
  litellm and all egress through the allowlisting `egress-proxy`. Returns a
  structured, cited report plus a link to the rendered, self-contained HTML
  report (served Tailscale-only via `reports-gateway`). Runs are unbilled and
  take minutes; one run at a time. The MCP server
  (`mcpo/deep-research/`) talks to the service with the token from
  `/opt/secrets/deep-research.token`; the same server is also registered in
  the host-side `opencode.json` (home-lab stack), so coding agents can
  call it too.
- **comfyui**: Native Streamable-HTTP MCP in the `comfyui-mcp` service,
  registered directly in Open WebUI as `http://comfyui-mcp:8000/mcp`
  (`type: mcp`). It is deliberately not routed through mcpo: the OpenAPI bridge
  would flatten image/GIF content. Tools cover image generation/editing,
  LTX-2.5 video, first-frame I2V, and GIF. See `../comfyui-mcp/README.md`.

### SearXNG (`searxng/`)

Privacy-respecting metasearch engine. Configuration is in [`searxng/config/settings.yml`](searxng/config/settings.yml).

Search fans out across default engines, then SearXNG merges, deduplicates and
ranks the combined results. Open WebUI takes the top 10 overall, not 10 per
engine. In native tool-calling mode the model chooses which pages to fetch;
the forced search pipeline fetches pages through the configured loader.

API backbone (default-enabled; subject to upstream quotas/availability):

- `exaapi` — the keyed Exa API (key from `/opt/secrets/exa.key`), the primary
  source.
- `exa keyless` — Exa's MCP endpoint (`mcp.exa.ai`), the same keyless mode
  OpenCode v2's WebSearch uses. Both Exa engines have weight 0.5, because they
  return mostly the same pages and would otherwise count twice.
- `parallel keyless` — Parallel's MCP endpoint (`mcp.parallel.ai`), its own
  index. The free tier is rate-limited and meant for personal use.
- `tinyfish keyless` / `tinyfish news` — TinyFish's MCP endpoint
  (`agent.tinyfish.ai/mcp`), web and news indexes.

Opt-in engines (registered but off the default fan-out; select with their
shortcut, e.g. `!scout`, or flip `disabled: false` to make them default):

- `web scout` (`!scout`) — local-agent search via `research-search`: one
  keyless websearch per query through the local bolt slot (Nemotron 3.5 Bolt,
  OpenCode SDK runner). Unbilled; slower than a direct API engine (~4–10 s
  warm, and cold requests still answer in ~10 s after the on-demand
  container boot). Authentication uses
  `/opt/secrets/research-search.token`.
- `tavily keyless` (`!tvl`) — Tavily's `X-Tavily-Access-Mode: keyless` REST
  mode, with a small shared quota that can return HTTP 429 quickly.

General searches also include DuckDuckGo. Startpage (`!sp`), Brave (`!br`) and
Mojeek (`!mjk`) are off since 2026-12-26: they only returned errors, and SearXNG
waits for its slowest engine, so a hanging Mojeek made every search take 15 s.
Wikipedia answers
short queries that match an article title; it needs `SEARXNG_CONTACT_URL` in
`.env`, a public contact URL that is sent to Wikimedia. CAPTCHA/access-denied suspension is one day
(DuckDuckGo's CAPTCHA is the exception: the engine is retried on the next search); 429
suspension is one minute (in memory, reset on restart). General Bing/Google
engines are off; other categories have their own defaults. TinEye and
DuckDuckGo autocomplete are on for the MCP server's reverse image search and
suggestions. News defaults are
`exaapi` and `tinyfish news`.

Open WebUI uses `http://searxng:8080/search?q=<query>`, JSON format and a result
count of 10. Its default page loader fetches directly: fetched sites see this
server's IP, and JavaScript-only pages may yield little content. Configure
search/loader settings through Open WebUI's administration UI, not direct SQL.

`searxng/engines/` holds the five small SearXNG engine modules; compose mounts
them individually into the image's `searx/engines/` directory (SearXNG loads an
engine by file name, and mounting a directory would shadow the bundled engines).
Note: SearXNG exits at startup if an engine module fails to *import*, so after a
`searxng/searxng:latest` image upgrade, check the modules still load (a quick
`/search?q=test&format=json` smoke test) — a missing host file only skips the
engine, but a broken import is fatal.

The shared MCP server (`/opt/stacks/mcp-searxng`) and trade-sentinel reach this
instance at `http://searxng:8080` over `stacks-shared`. MCPO exposes that MCP
server to Open WebUI; its package version is managed in the companion stack.

### Read-only library connectors (`library-mcp/`)

See [setup and checks](library-mcp/README.md) for private Nextcloud,
Paperless, FreshRSS, YouTube transcript and Immich MCP connections. Configure
the host secrets directory before starting the `library-mcp` service.

### Audiobookshelf MCP (`audiobookshelf-mcp/`)

Authenticated Streamable-HTTP MCP connector for Audiobookshelf podcast
management, built from [`audiobookshelf-mcp/`](audiobookshelf-mcp/) and mounted
into Open WebUI as a private tool server. Full tool, safety, and configuration
documentation: [`audiobookshelf-mcp/README.md`](audiobookshelf-mcp/README.md).

The Compose service starts with the stack, so a fresh deployment needs these
prerequisites first:

- the external network `audiobookshelf_default` (the network of an existing
  Audiobookshelf Compose deployment; adjust `compose.yml` if yours differs),
- secret files `/opt/secrets/audiobookshelf-mcp/abs_api_key` and
  `/opt/secrets/audiobookshelf-mcp/mcp_token`,
- `ABS_ALLOWED_LIBRARY_IDS` set to your podcast library ID(s) in the local,
  gitignored `.env` (see `.env.example`; the service refuses to start with it
  unset).

The repository's `compose.yml` enables podcast write tools for this service;
make sure that is intended before deploying. Register the MCP endpoint
(`http://audiobookshelf-mcp:8000/mcp`) as a private tool-server connection in
Open WebUI, restricted to the intended account.

### Optional Web Scout backend (`research-search/`)

The [research-search service](research-search/README.md) provides local-agent
search for SearXNG's opt-in `!scout` engine and an optional external page
loader. It is not Open WebUI's default search or loader. Each call runs the
web-scout runner (keyless websearch and page fetch through the local bolt slot —
Nemotron 3.5 Bolt via litellm) — unbilled, no third-party agent conversations.
Its bearer token lives in `/opt/secrets/research-search.token`.

## OpenCode in Open Terminal

`opencode/config/opencode.json` offers two providers and hides all others:

- **`llama-cpp/*`:** the local models, through LiteLLM. The container resolves
  `litellm` to `LAN_IP` and reads the key from `/run/secrets/litellm.key`, so
  anything running in the terminal can read that key. The model list is a copy
  of the one in `../opencode.json`; keep both in step.
- **`openai/*`:** needs a ChatGPT sign-in (`opencode auth login`). The `tier-*`
  subagents use these models.

Test it with the command at the top of `opencode/smoke_test.py`. After a config
change, `docker restart open-terminal`.

The terminal has its own network, shared only with Open WebUI, and gets one
variable from `/opt/secrets/open-terminal.env`: `OPEN_TERMINAL_API_KEY`, the
same value as in the terminal's connection in the Open WebUI admin settings.
Keep the two in step.

## Second terminal

`open-terminal-wife` is a terminal for a second account, with its home in
`terminal-wife/`. Two things are set up outside this repository:

- **Key:** `OPEN_TERMINAL_API_KEY=...` in `/opt/secrets/open-terminal-wife.env`.
- **Connection:** in the Open WebUI admin settings, a terminal with URL
  `http://open-terminal-wife:8000` and that key, granted to that account only.
  Keep **Open WebUI access** off: an admin can select this terminal too, and
  with access on, the terminal could then act as the admin.

## Audio & RAG embeddings

Everything runs on the CPU, without LiteLLM:

- **TTS:** the `phonon` service (Gradium Phonon 31M, English only). Voice
  `Maeve`; the other British female voices are Freya, Pippa, Elodie-Rose,
  Imogen, Lottie, Bryony and Tilly. German text is read with an English voice.
  Type the name into the voice field: Open WebUI cannot read Phonon's voice
  list and offers OpenAI's names instead, which all map to Maeve.
- **STT:** Open WebUI's built-in Whisper, model `small` (German and English).
  `base` is faster, `large-v3-turbo` was slower than real time on this CPU.
- **Embeddings:** `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`,
  384 dimensions, German and English. Downloaded once into `data/cache/embedding`.

Persisted Open WebUI settings override Compose defaults on existing installs.
Use the administration UI to change them:

| Key | Value |
|---|---|
| `audio.tts.engine` | `openai` |
| `audio.tts.openai.api_base_url` | `http://phonon:8880/v1` |
| `audio.tts.openai.api_key` | `not-needed` |
| `audio.tts.model` | `phonon-31m-en` |
| `audio.stt.engine` | empty (built-in Whisper) |
| `audio.stt.whisper_model` | `small` |
| `system_model.default` / `system_model.external` | empty (titles, tags use the chat's own model) |
| `rag.embedding_engine` | empty (built-in) |
| `audio.tts.voice` | `Maeve` |
| `rag.embedding_model` | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` |

For Voxtral (parked, see `../litellm/README.md`): both `api_base_url` keys
`http://<LAN_IP>:4000/v1`, both `api_key` the litellm master key, both engines
`openai`, models `voxtral-tts` / `voxtral-stt`, voice `auto`.

After changing embedding models/dimensions, reindex existing documents and
knowledge bases through Open WebUI before using their stored embeddings.

### Image generation & editing (`workflows/`)

**Current default (since 2026-12-31):** image generation and editing run on
the ComfyUI connection, with **Qwen-Image-2.1-Turbo** on the local stack
(`../comfyui`) via the lifecycle proxy `http://<LAN_IP>:8189` (details in
`../litellm/README.md`). ComfyUI's MCP tools use the same `workflows/` folder
directly; the connection keeps its own stored copy, so update it after
changing a workflow file. The edit workflow keeps Qwen's reference cache in
system RAM (`QwenImage21Cache`): on the GPU, an edit with four pictures at
1536 returned an empty image.

Open WebUI v0.13+ serves images through the **connections framework**:
`images.connections` plus `image_generation.default_model` /
`images.edit.default_model` (`{connection_id}:{model_id}`) are what
`/images/generations` and `/images/edit` resolve; the legacy single-engine
keys (`image_generation.engine` etc.) are inert once `images.connections`
exists.

The `ChatGPT Images` connection (openai type,
`http://chatgpt-images:8180/v1`, model `chatgpt-image`,
`../litellm/chatgpt_images/`) is retained but disabled. That stack's
`configure_webui.py` switches to it.

The live config is the `config` table of the gitignored `data/webui.db`;
the workflow files here are its reproducible mirror. Workflows:
`qwen_image_2_1_turbo_{t2i,edit}_api.json`. The base variants remain
available as alternatives.

Settings for the ComfyUI connection (Admin → Settings → Images; on migration
the legacy settings land in the connection — `engine`, `base_url` and
`api_key` become its `type`, `url` and `key`, the rest its `config`, with
edit keys under `edit_` names):

| Key | Value |
|---|---|
| `image_generation.engine` / `images.edit.engine` | `comfyui` |
| `image_generation.comfyui.workflow` | `workflows/qwen_image_2_1_turbo_t2i_api.json` |
| `images.edit.comfyui.workflow` | `workflows/qwen_image_2_1_turbo_edit_api.json` |
| `image_generation.model` / `images.edit.model` | `qwen_image_2.1_turbo_int8_convrot.safetensors` |
| `image_generation.size` | `2048x2048` (generation canvas; if changed, also change the workflow's encode `resolution`) |
| `images.edit.size` | `1536x1536` — its **width** becomes the edit resolution budget; a request's `size` overrides it |
| `*.comfyui.base_url` | `http://<LAN_IP>:8189` (lifecycle proxy, not `:8188`) |
| `*.comfyui.api_key` | empty |

Node maps (`*.comfyui.nodes`; ids per the active Turbo workflows):

- generation: `prompt`/`negative_prompt`→4, `model`/`unet_name`→1, `width`/`height`/`n`→5, `seed`→6 (`noise_seed`)
- edit: `image`→4 then reference slots 12..20 positionally, `prompt`→5, `model`→1, `seed`→6 (`noise_seed`), `width`→5 (`resolution`)

For edits, `size` is a **pixel-budget control**, not an exact output canvas:
only its width is mapped to Qwen's `resolution`; height is ignored. Use a square
value such as `1536x1536` to request about 2.36 MP. The actual dimensions preserve
the first reference image's aspect ratio and are rounded to multiples of 32.

**Multi-reference editing.** Qwen-Image-2.1 edits accept up to 10 images
(target + references) and are reference-based generation; the chat
`edit_image` tool passes `image_urls` lists end-to-end. Address references as
`<image2>`..`<image10>` (`<image1>` is the target). Unfilled workflow slots
carry the sentinel `multi_ref_unused.png`, which the lifecycle proxy strips
along with its unused alpha-join helper from `POST /prompt`
(`../litellm/comfyui_proxy/prompt_clean.py`); the ComfyUI
MCP exposes the same via `reference_images`.

Each edit image's RGB and mask outputs are recombined with `JoinImageWithAlpha`
before Qwen encoding, preserving input transparency. Active Turbo editing now
defaults to a 1536 resolution budget for finer detail, at greater latency and
memory cost; the base rollback workflow remains at 1024.

Use the administration UI/API, not direct database writes. The model setting
overrides the workflow's `unet_name`; keep both consistent. Do not map edit
`negative_prompt` or `steps` (the edit request sends neither). The edit
`width`→`resolution` mapping requires a non-empty edit size. Turbo uses
`SamplerCustom.noise_seed`; the base workflows use `KSampler.seed` and `steps`.

Rollback to the base model: point the two workflow keys at
`qwen_image_2_1_{t2i,edit}_api.json`, set both models to
`qwen_image_2.1_int8_convrot.safetensors`, `image_generation.size` to
`1024x1024`, `image_generation.steps` to `40`, `images.edit.size` to
`1024x1024`, and swap both node maps to
the base variants (the ids/keys above are Turbo-specific): generation adds
`steps`→6 and seeds via `"key": "seed"` (not `noise_seed`); edit points
`image` at `["4", "10", ..., "18"]` and also seeds via `"key": "seed"`,
keeping `prompt`→5, `model`→1 and `width`→5 (`resolution`) unchanged.

**Alternatives:** the `runpod` Compose profile enables the optional
[RunPod bridge](runpod-bridge/README.md). The `chatgpt-images` adapter
(`../litellm/chatgpt_images/`) is the **active default** for both image
generation and editing; its `configure_webui.py` manages the Open WebUI
image connection and the two default-model keys, and disables the ComfyUI
connection (kept for rollback).

### ComfyUI MCP (`comfyui-mcp`)

The `comfyui-mcp` service is a shared Streamable-HTTP MCP server for the local
ComfyUI stack. Open WebUI connects directly to
`http://comfyui-mcp:8000/mcp` with connection type `mcp`; the connection is
stored in `tool_server.connections` in `data/webui.db`. The old
`http://mcpo:8000/comfyui` OpenAPI entry and the corresponding mcpo server were
removed: mcpo's OpenAPI bridge flattens MCP image content, so GIF/video results
would not render correctly.

The same container serves opencode over the tailnet at
`https://<tailnet-host>:8444/mcp` (Tailscale Serve, tailnet-only).
The container publishes only `127.0.0.1:8011:8000` on the host and mounts only
the ComfyUI code, workflows, embeddings, input, and output directories. See
`../comfyui-mcp/README.md` for tools, timings, and the narrow mount list.

Tools: `image_status`, `generate_image`, `edit_image`, `generate_video`,
`generate_video_from_image`, `generate_gif`. Video needs the proxy's
`/recycle` handoff between the text encoder and the video DiT; the MCP does
that automatically.

## Ports

| Port | Service | Access |
|------|---------|--------|
| 3001 | Open WebUI | Loopback; remote access through the configured proxy |
| 8011 | comfyui-mcp | Loopback; tailnet through Tailscale Serve on 8444 |
| 8081 | SearXNG | Published on the host |

Other services run internally and are not exposed.

## Troubleshooting

```bash
docker compose ps
docker compose logs --tail 50 mcpo searxng open-webui
```

For MCP configuration changes, rerun `./start.sh`; do not edit the generated
secret file. For native extension updates, restart `open-webui`. Keep logs and
private configuration out of public issue reports.

## License

This project is provided as-is. Open WebUI and its dependencies have their own licenses.
