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
| `nextcloud` | Reachable HTTPS base URL, user ID and app password. Prefer a dedicated account with read-only shares. | List folders, search filenames and extract selected text, PDF or office files up to 12 MB. Binary documents go to the existing internal Tika service. |
| `paperless` | Browser base URL for links, API token for an account with document view permission. | Search titles and OCR text, then read a selected document by ID. |
| `freshrss` | Username and separate API password from the FreshRSS profile. Enable API access. | Filter the newest 50 unread entries without marking them read. |
| `youtube` | No sign-in. | Fetch existing public captions by video URL or ID. Captions may be absent or blocked by YouTube. |
| `immich` | Browser base URL for links and a key restricted to `asset.read`. | Immich v4 metadata search by UTC dates and exact city/country. Returns links without GPS coordinates or image data. |

Use the application root URLs without an API suffix. Paperless, FreshRSS and
Immich queries use their local Docker networks. Nextcloud must be reachable
without a browser login challenge or redirects. The connector uses WebDAV
authentication. It cannot narrow the source account's privileges outside the
tools, so grant only the needed files and permissions.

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

In a new chat, select each connector separately and test a lookup. Check an
actual document and photo link as well as a search result. `check.py` tests
one lookup per source without printing private content. It does not open a
private document or validate link destinations. Untrusted content in files,
feeds and transcripts may contain instructions; treat it as data.

To disable, turn off the corresponding connector in Admin Settings. To remove
the service, remove the five connections, stop `library-mcp` and revoke the
dedicated credentials at their sources. Keep unrelated connectors intact.

For offline tests, in this directory run `uv sync --frozen --no-install-project`
and `.venv/bin/python -m pytest -q`.
