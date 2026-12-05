"""OpenCode-runner-backed web search + fetch for Open WebUI.

Serves both of Open WebUI's `external` web contracts from one process:

  * Search engine:  POST /search  {"query", "count"}  -> [{"link", "title", "snippet"}]
  * Web loader:     POST /fetch   {"urls": [...]}     -> [{"page_content", "metadata"}]

All web access — searching AND page fetching — goes through the local
web-scout runner (runner/run.ts, a bun + OpenCode SDK process that performs
exactly one websearch or one webfetch per invocation and prints one JSON
line).  This service spawns the runner as a subprocess, harvests its JSON
result, and reshapes it into the contracts above — the runner never
synthesizes anything, that stays with whatever chat model Open WebUI is
using.

The runner is SSRF-guarded for fetch mode (private/reserved targets are
rejected before any session is created), so this server adds no direct
outbound-fetch attack surface of its own.

Search results are SERP-style only (title + content snippet per hit).

Stdlib only -- no third-party dependencies.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

logging.basicConfig(stream=sys.stdout, level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("research-search")


def _env_int(name: str, default: int | None, *, minimum: int = 0) -> int | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"{name} must be an integer (got {raw!r})")
    if value < minimum:
        raise SystemExit(f"{name} must be >= {minimum} (got {value})")
    return value


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise SystemExit(f"{name} must be a number (got {raw!r})")
    if value < minimum:
        raise SystemExit(f"{name} must be >= {minimum} (got {value})")
    return value


RUNNER_DIR = Path(__file__).resolve().parent / "runner"

# runner (web-scout) configuration
SCOUT_BUN = os.environ.get("SCOUT_BUN") or os.path.expanduser("~/.bun/bin/bun")
# Must stay under SearXNG's 25s engine timeout.
SCOUT_DEADLINE = _env_float("SCOUT_DEADLINE", 20.0, minimum=0.1)
SCOUT_MAX_CONCURRENT = _env_int("SCOUT_MAX_CONCURRENT", 3, minimum=1) or 3
# Bounded wait when acquiring the global runner semaphore (the model server
# is the bottleneck, so queued requests must not pile up unbounded).
SEM_WAIT_SECONDS = 5.0

PORT = _env_int("PORT", 8080) or 8080
MAX_BODY_BYTES = _env_int("MAX_BODY_BYTES", 2 * 1024 * 1024) or 2 * 1024 * 1024

# search contract
DEFAULT_COUNT = _env_int("DEFAULT_COUNT", 8, minimum=1) or 8
MAX_COUNT = _env_int("MAX_COUNT", 20, minimum=1) or 20
SNIPPET_MAX = _env_int("SNIPPET_MAX", 8000) or 8000
SNIPPET_ENTRY_MAX = _env_int("SNIPPET_ENTRY_MAX", 500, minimum=1) or 500

# fetch contract
MAX_URLS = _env_int("MAX_URLS", 20, minimum=1) or 20


def _read_secret(value: str | None, file_env: str | None) -> str:
    """Read a secret from env, or from a *_FILE (raw token file)."""
    if file_env:
        path = os.environ.get(file_env)
        if path:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as fh:
                    return fh.read().strip()
            log.error("%s points at %s, which does not exist", file_env, path)
    return (value or "").strip()


RESEARCH_TOKEN = _read_secret(os.environ.get("RESEARCH_TOKEN"), "RESEARCH_TOKEN_FILE")
# Bytes form: HTTP headers are decoded latin-1, so they may contain non-ASCII
# characters, and hmac.compare_digest rejects str operands with non-ASCII chars.
_EXPECTED_AUTHORIZATION = f"Bearer {RESEARCH_TOKEN}".encode("utf-8")

# Global cap on concurrent runner invocations, shared by /search and /fetch:
# every invocation occupies one slot on the model server.
_SEMAPHORE = threading.BoundedSemaphore(SCOUT_MAX_CONCURRENT)


class RunnerError(Exception):
    """The web-scout runner failed, timed out, or returned unparseable output.

    Carries the runner's exit code and the "error" field of its JSON line
    when present, so HTTP mapping can distinguish no_results / overload /
    upstream failure.
    """

    def __init__(
        self,
        message: str,
        *,
        exit_code: int | None = None,
        error: str | None = None,
        payload: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.error = error
        self.payload = payload


def _runner_env() -> dict:
    """Environment for the runner subprocess (XDG isolation + proxy lever)."""
    env = dict(os.environ)
    # Keyless websearch: make sure no Exa credentials leak into the runner.
    env.pop("EXA_API_KEY", None)
    env.pop("OPENCODE_ENABLE_EXA", None)
    # Keep the embedded host's config/data/state/cache inside the runner dir.
    xdg = RUNNER_DIR / ".state" / "xdg"
    env["XDG_CONFIG_HOME"] = str(xdg / "config")
    env["XDG_DATA_HOME"] = str(xdg / "data")
    env["XDG_STATE_HOME"] = str(xdg / "state")
    env["XDG_CACHE_HOME"] = str(xdg / "cache")
    # Optional egress lever: route the runner's web egress through SCOUT_PROXY.
    # Unset = untouched. With the network-sandbox deployment, set
    # SCOUT_PROXY_KEEP_LAN_DIRECT=false so even the litellm gateway goes
    # through the allowlisting proxy (the sandbox network has no direct LAN
    # route anyway); default true keeps litellm direct for host-side runs.
    proxy = (os.environ.get("SCOUT_PROXY") or "").strip()
    if proxy:
        env["HTTPS_PROXY"] = proxy
        env["HTTP_PROXY"] = proxy
        no_proxy = [p.strip() for p in (env.get("NO_PROXY") or "").split(",") if p.strip()]
        keep_lan_direct = (os.environ.get("SCOUT_PROXY_KEEP_LAN_DIRECT", "true").strip().lower()
                           not in ("0", "false", "no", "off"))
        # LAN hosts that bypass the proxy while SCOUT_PROXY_KEEP_LAN_DIRECT is
        # on (comma-separated, e.g. the litellm gateway for host-side runs).
        # The deployed container sets SCOUT_PROXY_KEEP_LAN_DIRECT=false, so all
        # egress — litellm included — goes through the allowlisting proxy.
        lan_hosts = tuple(h.strip() for h in
                          (os.environ.get("SCOUT_PROXY_LAN_HOSTS") or "").split(",")
                          if h.strip())
        local_hosts = ("localhost", "127.0.0.1", *lan_hosts) if keep_lan_direct \
            else ("localhost", "127.0.0.1")
        for local in local_hosts:
            if local not in no_proxy:
                no_proxy.append(local)
        env["NO_PROXY"] = ",".join(no_proxy)
    return env


def run_runner(mode_args: list[str], *, timeout: float) -> dict:
    """Invoke the web-scout runner once and return its parsed JSON line.

    mode_args are the runner CLI args after "run.ts" (e.g. ["--mode",
    "search", "--query", q, "--count", "5"]).  The runner prints exactly one
    JSON line on stdout; we take the last non-empty line.  Any nonzero exit,
    timeout, or unparseable stdout raises RunnerError.
    """
    cmd = [SCOUT_BUN, "run", "run.ts", *mode_args]
    env = _runner_env()

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(RUNNER_DIR),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise RunnerError(f"runner timed out after {timeout}s", error="timeout") from exc
    except OSError as exc:
        raise RunnerError(f"cannot start runner {SCOUT_BUN}: {exc}", error="runner_unavailable") from exc

    if proc.stderr.strip():
        log.debug("runner stderr: %s", proc.stderr.strip()[:500])

    line = ""
    for candidate in reversed((proc.stdout or "").splitlines()):
        if candidate.strip():
            line = candidate.strip()
            break
    payload: dict | None = None
    if line:
        try:
            parsed = json.loads(line)
            if isinstance(parsed, dict):
                payload = parsed
        except Exception:
            payload = None

    if proc.returncode != 0 or payload is None or payload.get("ok") is not True:
        error = payload.get("error") if payload else None
        raise RunnerError(
            f"runner failed (exit {proc.returncode})" + (f": {error}" if error else ""),
            exit_code=proc.returncode,
            error=error,
            payload=payload,
        )
    return payload


# --------------------------------------------------------------------------
# Search / fetch flows
# --------------------------------------------------------------------------

def search_results(query: str, count: int) -> list[dict]:
    """Full /search flow: one runner websearch -> Open WebUI contract items.

    Results are SERP-style only (title + content snippet per hit); no direct
    page fetching.  The chat model can request full pages via /fetch when a
    result matters.
    """
    count = max(1, min(count, MAX_COUNT))
    if not _SEMAPHORE.acquire(timeout=SEM_WAIT_SECONDS):
        raise RunnerError("runner concurrency limit reached", error="overloaded")
    started = time.monotonic()
    try:
        payload = run_runner(
            ["--mode", "search", "--query", query, "--count", str(count)],
            timeout=SCOUT_DEADLINE,
        )
    finally:
        _SEMAPHORE.release()
    latency_ms = int((time.monotonic() - started) * 1000)
    results = payload.get("results")
    results = results if isinstance(results, list) else []
    log.info(
        "search ok mode=%s provider=%s results=%d latency_ms=%d",
        payload.get("mode"), payload.get("provider"), len(results), latency_ms,
    )
    items: list[dict] = []
    for r in results[:MAX_COUNT]:
        if not isinstance(r, dict) or not r.get("url"):
            continue
        snippet = r.get("content") or ""
        if len(snippet) > SNIPPET_ENTRY_MAX:
            snippet = snippet[:SNIPPET_ENTRY_MAX]
        if len(snippet) > SNIPPET_MAX:
            snippet = snippet[:SNIPPET_MAX]
        items.append({
            "link": r["url"],
            "title": (r.get("title") or r["url"]).strip(),
            "snippet": snippet,
        })
    if not items:
        raise RunnerError("runner returned no search results", error="no_results", exit_code=3)
    return items


def fetch_one(url: str) -> dict | None:
    """Fetch one URL via one runner webfetch invocation.

    Returns an Open WebUI Document, or None when the URL fails (SSRF
    rejection, tool/agent failure, deadline, or semaphore wait timeout).
    """
    if not _SEMAPHORE.acquire(timeout=SEM_WAIT_SECONDS):
        log.warning("fetch skipped (runner concurrency limit) for %s", url)
        return None
    try:
        payload = run_runner(["--mode", "fetch", "--url", url], timeout=SCOUT_DEADLINE)
    except RunnerError as exc:
        log.warning(
            "fetch failed for %s: exit=%s error=%s", url, exc.exit_code, exc.error
        )
        return None
    finally:
        _SEMAPHORE.release()
    return {
        "page_content": payload.get("content") or "",
        "metadata": {
            "source": url,
            "url": url,
            "title": "",
            "truncated": payload.get("truncated") is True,
            "fetch_mode": "agent_page",
        },
    }


def fetch_urls(urls: list[str]) -> list[dict]:
    """Full /fetch flow: one runner webfetch per URL -> Open WebUI Documents."""
    with ThreadPoolExecutor(max_workers=SCOUT_MAX_CONCURRENT) as pool:
        outcomes = list(pool.map(fetch_one, urls))
    docs = [doc for doc in outcomes if doc]
    failures = [url for url, doc in zip(urls, outcomes) if not doc]
    if failures:
        log.warning("failed URLs: %s", failures)
    return docs


# --------------------------------------------------------------------------
# HTTP layer
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "research-search/2.0"
    timeout = 60

    def _send(self, status: int, body) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        if not RESEARCH_TOKEN:
            return True  # no token configured -> open (dev only)
        auth = self.headers.get("Authorization", "")
        return hmac.compare_digest(
            auth.encode("utf-8", "surrogateescape"), _EXPECTED_AUTHORIZATION
        )

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send(400, {"error": "invalid Content-Length"})
            return None
        if length < 0:
            self._send(400, {"error": "invalid Content-Length"})
            return None
        if length > MAX_BODY_BYTES:
            self._send(413, {"error": "request body too large"})
            return None
        try:
            body = self.rfile.read(length) if length else b"{}"
            payload = json.loads(body or b"{}")
            if not isinstance(payload, dict):
                self._send(400, {"error": "invalid_json"})
                return None
            return payload
        except Exception:
            self._send(400, {"error": "invalid_json"})
            return None

    def do_GET(self):  # noqa: N802
        if self.path in ("/", "/health", "/healthz"):
            self._send(200, {"status": "ok", "backend": "opencode-runner"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        if self.path not in ("/", "/search", "/fetch", "/contents"):
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            log.warning("Rejected request with bad/missing token")
            self._send(401, {"error": "unauthorized"})
            return

        payload = self._read_json()
        if payload is None:
            return

        if self.path in ("/", "/search"):
            self._handle_search(payload)
        else:
            self._handle_fetch(payload)

    def _handle_search(self, payload: dict) -> None:
        query = payload.get("query")
        if not isinstance(query, str) or not query.strip():
            self._send(400, {"error": "missing 'query' string"})
            return
        count = payload.get("count")
        if not isinstance(count, int) or count < 1:
            count = DEFAULT_COUNT
        try:
            results = search_results(query.strip(), count)
        except RunnerError as exc:
            if exc.error == "no_results":
                log.error("search returned no results")
                self._send(502, {"error": "internal_error"})
                return
            if exc.exit_code == 4 or exc.error in ("timeout", "overloaded"):
                log.warning("search overloaded (exit=%s error=%s)", exc.exit_code, exc.error)
                self._send(503, {"error": "overloaded"})
                return
            if exc.exit_code == 3:
                log.error("search upstream failure (error=%s)", exc.error)
                self._send(502, {"error": "upstream_error"})
                return
            log.error("search failed: %s", exc)
            self._send(502, {"error": "internal_error"})
            return
        except Exception as exc:
            log.error("search failed: %s", type(exc).__name__)
            self._send(502, {"error": "internal_error"})
            return
        self._send(200, results)

    def _handle_fetch(self, payload: dict) -> None:
        raw_urls = payload.get("urls")
        if isinstance(payload.get("url"), str):
            raw_urls = [payload["url"]]
        if not isinstance(raw_urls, list) or not raw_urls:
            self._send(400, {"error": "missing 'urls' list"})
            return
        seen: set[str] = set()
        urls = []
        for url in raw_urls:
            if isinstance(url, str) and url.strip() and url not in seen:
                seen.add(url)
                urls.append(url.strip())
        urls = urls[:MAX_URLS]
        try:
            docs = fetch_urls(urls)
        except Exception as exc:
            log.error("fetch failed: %s", type(exc).__name__)
            self._send(502, {"error": "internal_error"})
            return
        if not docs:
            # Every requested URL failed. Surface it rather than returning
            # 200 [], which Open WebUI would silently turn into empty content.
            self._send(502, {"error": "no content extracted", "urls": urls})
            return
        # Open WebUI iterates the top-level JSON value as the document list.
        self._send(200, docs)

    def log_message(self, fmt, *args):  # quieter, structured-ish logging
        log.info("%s - %s", self.address_string(), fmt % args)


def _startup_missing() -> list[str]:
    """Fail-closed startup checks: return the list of missing requirements."""
    missing = []
    if not RESEARCH_TOKEN:
        missing.append("RESEARCH_TOKEN / RESEARCH_TOKEN_FILE")
    if not (os.path.isfile(SCOUT_BUN) and os.access(SCOUT_BUN, os.X_OK)):
        missing.append(f"SCOUT_BUN executable at {SCOUT_BUN}")
    runner_script = RUNNER_DIR / "run.ts"
    if not runner_script.is_file():
        missing.append(f"runner script at {runner_script}")
    return missing


if __name__ == "__main__":
    missing = _startup_missing()
    if missing:
        log.error("Refusing to start: %s required", ", ".join(missing))
        sys.exit(1)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log.info(
        "research-search listening on 0.0.0.0:%s (backend opencode-runner, bun %s)",
        PORT, SCOUT_BUN,
    )
    server.serve_forever()
