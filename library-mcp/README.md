# Read-only connectors for Open WebUI

One container serves five independently authenticated Streamable HTTP endpoints.
Enable just the connectors needed in a chat. Only use a trusted model for private
content: the selected model receives tool results and Open WebUI can retain them
in chat history. Read-only tools do not protect against disclosure to a model.

## Install

On the Open WebUI host, as the owner (UID 1000), outside Agentbox:

```sh
cd /opt/stacks/webui
python3 library-mcp/setup.py sources
python3 library-mcp/setup.py configure
docker compose up -d --no-deps --build --wait library-mcp
docker compose exec -T library-mcp /app/.venv/bin/python check.py
```

`sources` lists service filenames and relevant variable names, without values.
`configure` offers to reuse recognized API credentials after confirmation.
It skips already configured sources and generates a separate random
bearer for each, and writes `/opt/secrets/library-mcp/library.json` (0600).
Only this directory is mounted for credentials. Do not copy it into Git.
To start with a subset or update existing credentials, pass service names,
e.g. `configure youtube` or `configure nextcloud paperless`. Recreate or
restart the container after credential changes.

| Name | Credentials and scope | Read operations |
|---|---|---|
| `nextcloud` | Reachable HTTPS base URL, user ID and app password. Prefer a dedicated account with read-only shares. | List folders, search filenames, read TXT/MD/CSV/JSON up to 10 MB or PDF/office files up to 100 MB. View PDF pages from files up to 100 MB or JPEG/MPO, PNG, WebP, GIF, BMP and TIFF images up to 50 MB. |
| `paperless` | Browser base URL for links, API token for an account with document view permission. | Search indexed titles and OCR text, filter by exact case-insensitive correspondent/tag/type or inclusive creation dates, read OCR text, or view preview pages by ID. Search and read include download links; log in to Paperless in the browser to use them. The default download serves the archive if available; the original link always requests the original. |
| `freshrss` | Username and separate API password from the FreshRSS profile. Enable API access. | List folders and feed titles. Find articles by topic in title, text or feed name, optionally filtered by folder or feed, unread by default (`include_read` adds already-read articles), paged with `continuation`. Never marks articles read. |
| `youtube` | No sign-in. | Fetch existing public captions by video URL or ID, in the original spoken language unless another is requested. Captions may be absent or blocked by YouTube. |
| `immich` | Browser base URL for links and a key with `asset.read` for search and `asset.view` for previews. | Immich v4 search by UTC dates and exact city/country, optionally with a semantic query when Immich smart search is enabled. Returns photo IDs and links. View JPEG previews for up to six IDs at a time. No originals or GPS data. |

Use the application root URLs without an API suffix. Paperless, FreshRSS and
Immich queries use their local Docker networks. Nextcloud must be reachable
without a browser login challenge or redirects. The connector uses WebDAV
authentication. It cannot narrow the source account's privileges outside the
tools, so grant only the needed files and permissions.

Nextcloud file listings and searches return up to 100 entries (default 15).
Paperless search, Immich metadata and smart search, and FreshRSS article lookup
return up to 20 results each. `truncated` indicates more results matched than
were returned. A FreshRSS call scans at most 1000 articles in batches of 200;
if `truncated` is true, pass its `continuation` unchanged to resume exactly
after the last article returned, without skipping or repeating entries.

Use a `read` tool for text (12,000 characters per chunk; continue with
`next_offset`). Nextcloud sends binary documents to the internal Tika service
with a 32 MB extracted-text response limit and does not cache extracted text.
Nextcloud reads and all previews share one slot and have a 180-second call
budget, including time waiting for the slot. Their HTTP read/write inactivity
timeout is 120 seconds. Other calls have a 45-second call budget.
Tika runs the `-full` image with Tesseract for German and English
(`../tika/tika-config.json`). OCR takes about 3–6 seconds per dense page and
Tika returns no text until OCR finishes, so scans of roughly 30 pages can time
out. Use `nextcloud_view` for selected PDF pages.
The connector keeps its filesystem read-only and buffers large bodies in a
bounded `/tmp` tmpfs. The Tika parser may impose its own resource/time limits.

Use a `view` tool when the model needs pixels. PDF tools render up to four pages
at a time, starting at page 1; continue with `next_page`. Paperless previews
may be PDFs or images. Document views output JPEGs with a longest side of about
1280 px, and Immich previews use up to 1024 px. Each render runs in a worker
process with a 60-second timeout. The worker is killed if the render times out
or is cancelled. The decoding limit is 100 megapixels for JPEG/MPO and
40 megapixels for other raster formats. Only the first frame of an image is
shown. JPEG previews are orientation-corrected and omit source metadata,
including EXIF/GPS. In Open WebUI, use the direct MCP connection with a
tool-capable, vision-capable model and native function calling, with the
model's Vision capability enabled.

## Register and test

```sh
python3 library-mcp/setup.py register --login
```

This step prompts for the local Open WebUI admin email and password, signs in
at `127.0.0.1:3001` and signs out the temporary API session on completion.
The script does not save the admin credentials. Without `--login` it accepts
an existing Open WebUI admin bearer with access to the users and connectors routes.
It checks for exactly one administrator, verifies discovery before saving,
preserves other connectors and grants only the administrator read access.
Avoid concurrent admin edits. No model is opted in automatically.
Existing connections discover new tools automatically on subsequent requests
after updating the connector. If a function name filter is configured, allow
the new names there.

In a new chat, select each connector separately and test a lookup. Check an
actual document and photo link as well as a search result. `check.py` tests a
lookup per source and opens one preview per visual source if a match is
available. It reports status without printing private content or validating
link destinations. If there is no suitable Nextcloud file in the first
root listing, pass `--nextcloud-path` with the relative path of a test image or
PDF. Untrusted content in files, feeds and transcripts may contain
instructions; treat it as data.

To disable, turn off the corresponding connector in Admin Settings. To remove
the service, remove the five connections, stop `library-mcp` and revoke the
dedicated credentials at their sources. Keep unrelated connectors intact.

For offline tests, in this directory run `uv sync --frozen --no-install-project`
and `.venv/bin/python -m pytest -q`.
