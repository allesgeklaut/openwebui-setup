"""Deep Research service: OpenCode-SDK runner behind a small HTTP API.

One POST /research runs a FULL autonomous research turn (websearches, page
fetches, python verification via the runner in runner/), validates the
agent's report.json against the fail-closed contract, drives up to
DR_MAX_REPAIRS repair turns through the runner's stdin protocol, mirrors
source images, and renders the deterministic HTML report.  The HTTP layer
follows research-search/app.py: stdlib-only, token auth, fail-closed
startup, semaphore(1) around the expensive model-server turn.

Endpoints:
  POST   /research            {question} -> markdown digest + report links
  GET    /reports/            index page (management: view + delete)
  GET    /reports/<id>?k=key  report HTML (capability key, no token)
  GET    /reports/<id>/assets/<name>?k=key  mirrored image
  DELETE /reports/<id>        (API token) remove run + report
  GET    /health

Stdlib only.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import queue
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import report  # noqa: E402

logging.basicConfig(stream=sys.stdout, level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("deep-research")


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


BASE_DIR = Path(__file__).resolve().parent
RUNNER_DIR = BASE_DIR / "runner"
STATE_DIR = Path(os.environ.get("DR_STATE_DIR") or BASE_DIR / "state" / "reports")

DR_BUN = os.environ.get("DR_BUN") or os.path.expanduser("~/.bun/bin/bun")
DR_DEADLINE = _env_float("DR_DEADLINE", 1200.0, minimum=60.0)
DR_MAX_REPAIRS = _env_int("DR_MAX_REPAIRS", 2, minimum=0) or 0
DR_TTL_DAYS = _env_float("DR_TTL_DAYS", 7.0, minimum=0.1)
DR_PUBLIC_BASE = (os.environ.get("DR_PUBLIC_BASE") or "").strip().rstrip("/")
MAX_BODY_BYTES = _env_int("DR_MAX_BODY_BYTES", 64 * 1024) or 64 * 1024
QUESTION_MAX = 2000
MAX_ASSET_BYTES = 5 * 1024 * 1024
SEM_WAIT_SECONDS = 2.0
MODEL_ID = "unknown"
try:
    # The runner's own config is the single source of truth for the model;
    # the meta.json label follows it instead of naming a route here.
    _runner_cfg = json.loads(
        (BASE_DIR / "runner" / "opencode.json").read_text(encoding="utf-8"))
    MODEL_ID = _runner_cfg["agents"][_runner_cfg["default_agent"]]["model"]
    MODEL_ID = MODEL_ID.split("/", 1)[-1]
except (OSError, ValueError, KeyError, TypeError, AttributeError):
    pass
# Watchdog grace past the runner's own deadline before the service kills it.
_GRACE_SECONDS = 60.0


def _read_secret(value: str | None, file_env: str) -> str:
    path = os.environ.get(file_env)
    if path:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                return fh.read().strip()
        log.error("%s points at %s, which does not exist", file_env, path)
    return (value or "").strip()


RESEARCH_TOKEN = _read_secret(os.environ.get("DR_TOKEN"), "DR_TOKEN_FILE")
_EXPECTED_AUTHORIZATION = f"Bearer {RESEARCH_TOKEN}".encode("utf-8")

_SEMAPHORE = threading.BoundedSemaphore(1)


class ResearchError(Exception):
    def __init__(self, message: str, *, kind: str, errors: list[str] | None = None):
        super().__init__(message)
        self.kind = kind  # busy | agent | validation | internal | deadline
        self.errors = errors or []


# ------------------------------------------------------------------- storage


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _meta_path(run_dir: Path) -> Path:
    return run_dir / "meta.json"


def _write_meta(run_dir: Path, meta: dict) -> None:
    tmp = run_dir / "meta.json.tmp"
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(_meta_path(run_dir))


def _read_meta(run_dir: Path) -> dict | None:
    try:
        return json.loads(_meta_path(run_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _list_runs() -> list[dict]:
    entries = []
    if STATE_DIR.is_dir():
        for run_dir in STATE_DIR.iterdir():
            if not run_dir.is_dir():
                continue
            meta = _read_meta(run_dir)
            if meta is None:
                continue
            meta["report_html"] = (run_dir / "report.html").is_file()
            entries.append(meta)
    entries.sort(key=lambda m: m.get("created", ""), reverse=True)
    return entries


def _view_url(rid: str, view_key: str) -> str:
    base = DR_PUBLIC_BASE or f"http://127.0.0.1:{PORT}"
    return f"{base}/reports/{rid}?k={view_key}"


def _valid_view_key(key: str) -> bool:
    """True when key matches an existing run's view key (constant time).

    The index accepts this as an alternative to the bearer token so report
    pages can link to it with their own capability key — no anonymous
    enumeration, no second secret to manage.
    """
    if not key:
        return False
    for m in _list_runs():
        vk = m.get("view_key")
        if vk and hmac.compare_digest(key, vk):
            return True
    return False


def sweep_ttl(*, now: float | None = None) -> int:
    """Delete runs older than DR_TTL_DAYS; returns number removed."""
    now = time.time() if now is None else now
    cutoff = now - DR_TTL_DAYS * 86400
    removed = 0
    if not STATE_DIR.is_dir():
        return 0
    for run_dir in STATE_DIR.iterdir():
        if not run_dir.is_dir():
            continue
        meta_file = _meta_path(run_dir)
        try:
            stamp = meta_file.stat().st_mtime
        except OSError:
            continue
        if stamp >= cutoff:
            continue
        status = (_read_meta(run_dir) or {}).get("status")
        if status == "running":
            continue  # crash-recovery orphan: keep for inspection
        shutil.rmtree(run_dir, ignore_errors=True)
        removed += 1
        log.info("TTL sweep removed %s", run_dir.name)
    return removed


def _sweeper_loop() -> None:
    while True:
        try:
            sweep_ttl()
        except Exception:
            log.exception("TTL sweep failed")
        time.sleep(3600)


# ------------------------------------------------------------- runner driver


def _runner_env() -> dict:
    env = dict(os.environ)
    env.pop("EXA_API_KEY", None)
    env.pop("OPENCODE_ENABLE_EXA", None)
    xdg = RUNNER_DIR / ".state" / "xdg"
    env["XDG_CONFIG_HOME"] = str(xdg / "config")
    env["XDG_DATA_HOME"] = str(xdg / "data")
    env["XDG_STATE_HOME"] = str(xdg / "state")
    env["XDG_CACHE_HOME"] = str(xdg / "cache")
    proxy = (os.environ.get("DR_PROXY") or "").strip()
    if proxy:
        env["HTTPS_PROXY"] = proxy
        env["HTTP_PROXY"] = proxy
        no_proxy = [p.strip() for p in (env.get("NO_PROXY") or "").split(",") if p.strip()]
        keep_lan_direct = (os.environ.get("DR_PROXY_KEEP_LAN_DIRECT", "true").strip().lower()
                           not in ("0", "false", "no", "off"))
        # LAN hosts that bypass the proxy while DR_PROXY_KEEP_LAN_DIRECT is on
        # (comma-separated, e.g. the litellm gateway for host-side runs).
        # The deployed container sets DR_PROXY_KEEP_LAN_DIRECT=false, so all
        # egress — litellm included — goes through the allowlisting proxy.
        lan_hosts = tuple(h.strip() for h in
                          (os.environ.get("DR_PROXY_LAN_HOSTS") or "").split(",")
                          if h.strip())
        local_hosts = ("localhost", "127.0.0.1", *lan_hosts) if keep_lan_direct \
            else ("localhost", "127.0.0.1")
        for local in local_hosts:
            if local not in no_proxy:
                no_proxy.append(local)
        env["NO_PROXY"] = ",".join(no_proxy)
    return env


def _spawn_runner(question: str, run_dir: Path, deadline_seconds: float):
    """Start the runner subprocess.  Seam for tests: override this."""
    cmd = [
        DR_BUN, "run", "run.ts",
        "--question", question,
        "--run-dir", str(run_dir),
        "--events-log", str(run_dir / "events.jsonl"),
        "--deadline", str(int(deadline_seconds)),
    ]
    return subprocess.Popen(
        cmd, cwd=str(RUNNER_DIR), env=_runner_env(),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, bufsize=1,
    )


def _repair_prompt(report_path: Path, errors: list[str]) -> str:
    listed = "\n".join(f"- {e}" for e in errors[:8])
    return (
        "Your report.json failed validation against the required schema:\n"
        f"{listed}\n\n"
        f"Fix report.json in place at {report_path} -- same schema, all keys "
        "required, no extra keys. Do not run new web searches unless a fix "
        "requires a number you do not have. Reply exactly: REPORT DONE"
    )


def drive_research(question: str, run_dir: Path, *, deadline_seconds: float,
                   max_repairs: int = DR_MAX_REPAIRS) -> dict:
    """Run the full turn + bounded repair loop.  Returns outcome details.

    The runner prints one JSON summary line per turn; the service validates
    report.json after each turn and either sends one repair message on
    stdin or closes stdin (EOF ends the runner cleanly).
    """
    report_path = run_dir / "report.json"
    deadline_at = time.monotonic() + deadline_seconds + _GRACE_SECONDS  # grace to kill
    proc = _spawn_runner(question, run_dir, deadline_seconds)

    lines: queue.Queue = queue.Queue()
    stderr_tail: list[str] = []
    stop = threading.Event()

    def pump(stream, sink_lines=False):
        try:
            for line in stream:
                if stop.is_set():
                    break
                if sink_lines:
                    stderr_tail.append(line)
                    del stderr_tail[:-20]
                else:
                    lines.put(line)
        except (ValueError, OSError):
            pass
        finally:
            if not sink_lines:
                lines.put(None)  # EOF marker

    threading.Thread(target=pump, args=(proc.stdout,), daemon=True).start()
    threading.Thread(target=pump, args=(proc.stderr, True), daemon=True).start()

    def kill() -> None:
        stop.set()
        try:
            proc.kill()
        except OSError:
            pass

    repairs = 0
    summary: dict | None = None
    errors: list[str] = []
    try:
        while True:
            remaining = deadline_at - time.monotonic()
            if remaining <= 0:
                raise ResearchError("research deadline exceeded", kind="deadline")
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                raise ResearchError("research deadline exceeded", kind="deadline")
            if line is None:
                detail = "".join(stderr_tail[-5:])[-400:].strip()
                raise ResearchError(
                    f"runner exited before finishing (code {proc.returncode})"
                    + (f": {detail}" if detail else ""),
                    kind="agent",
                )
            line = line.strip()
            if not line:
                continue
            try:
                summary = json.loads(line)
            except ValueError:
                raise ResearchError(f"runner printed unparseable summary: {line[:200]}", kind="agent")
            if summary.get("ok") is not True:
                raise ResearchError(
                    f"agent turn failed: {summary.get('error', 'unknown')}", kind="agent",
                    errors=[str(summary.get("error", ""))],
                )
            try:
                data = json.loads(report_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                errors = [f"report.json unreadable: {exc}"]
            else:
                errors = report.validate_report(data)
            if not errors:
                break
            if repairs >= max_repairs:
                raise ResearchError(
                    "report.json still invalid after repairs", kind="validation", errors=errors,
                )
            repairs += 1
            log.info("repair round %d: %d validation error(s)", repairs, len(errors))
            message = json.dumps({"text": _repair_prompt(report_path, errors)}) + "\n"
            try:
                proc.stdin.write(message)
                proc.stdin.flush()
            except (ValueError, OSError, AttributeError):
                raise ResearchError("runner stdin closed during repair", kind="agent")

        # Valid: EOF ends the runner cleanly; it should exit 0.
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (ValueError, OSError):
            pass
        proc.wait(timeout=60)
        if proc.returncode not in (0, None):
            raise ResearchError(f"runner exited {proc.returncode} after valid report", kind="agent")
    except ResearchError:
        kill()
        proc.wait(timeout=30)
        raise
    finally:
        stop.set()
        try:
            if proc.stdin is not None and not proc.stdin.closed:
                proc.stdin.close()
        except (ValueError, OSError):
            pass

    return {"repairs": repairs, "summary": summary or {}}


# ------------------------------------------------------------ asset mirroring

_CTYPE_EXT = {
    "image/png": "png", "image/jpeg": "jpg", "image/gif": "gif",
    "image/webp": "webp", "image/svg+xml": "svg", "image/x-icon": "ico",
}


MIRROR_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _fetch_bytes(url: str, *, timeout: float):
    """Fetch an asset.  Seam for tests.  Honors proxy env vars.

    Browser-ish headers: many image origins 403 the default
    Python-urllib user agent outright.
    """
    req = urllib.request.Request(
        url,
        headers={"User-Agent": MIRROR_UA, "Accept": "image/*,*/*;q=0.8"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        ctype = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        blob = response.read(MAX_ASSET_BYTES + 1)
    return blob, ctype


def _mirror_proxy_for(url: str) -> str | None:
    """The proxy this asset fetch is routed through, or None.

    Mirrors urllib's scheme-specific env resolution (HTTPS_PROXY for
    https, HTTP_PROXY for http) plus a simple NO_PROXY suffix check.
    """
    scheme = urllib.parse.urlparse(url).scheme.lower()
    var = "https_proxy" if scheme == "https" else "http_proxy"
    proxy = os.environ.get(var) or os.environ.get(var.upper()) or ""
    proxy = proxy.strip()
    if not proxy:
        return None
    bypass = os.environ.get("no_proxy") or os.environ.get("NO_PROXY") or ""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    for entry in bypass.split(","):
        entry = entry.strip().lower()
        if not entry:
            continue
        # Curl NO_PROXY semantics: ".example" matches any subdomain;
        # "example" matches the host itself and its subdomains.
        if entry.startswith("."):
            bypassed = host.endswith(entry)
        else:
            bypassed = host == entry or host.endswith("." + entry)
        if bypassed:
            return None
    return proxy


def _target_allowed(url: str) -> bool:
    """SSRF guard: only public global http(s) targets may be mirrored.

    When local DNS resolves the host, every address must be globally
    routable. The sandboxed deployment has no external DNS at all, so
    resolution fails for legitimate public hosts; in that case the fetch
    is only allowed when it is routed through the egress proxy, which
    resolves the target itself and enforces the same public-only rule
    server side.
    """
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return False
        infos = socket.getaddrinfo(parsed.hostname, None)
    except (OSError, ValueError):
        return _mirror_proxy_for(url) is not None
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if not address.is_global:
            return False
    return True


def mirror_assets(run_dir: Path, data: dict) -> None:
    """Mirror agent-listed images locally (bounded, SSRF-guarded).

    Sets data["assets"][i]["local"] to the stored filename on success;
    failures fall back to hotlinking the original URL.
    """
    assets = data.get("assets")
    if not isinstance(assets, list):
        return
    out = []
    for idx, asset in enumerate(assets, 1):
        copy = dict(asset) if isinstance(asset, dict) else {}
        url = copy.get("url", "") if isinstance(copy, dict) else ""
        if not (isinstance(url, str) and _target_allowed(url)):
            log.info("asset mirror skipped (guard): %.120s", url)
            out.append(copy)
            continue
        try:
            blob, ctype = _fetch_bytes(url, timeout=15.0)
        except Exception as exc:
            log.info("asset mirror failed (%s): %s", url[:120], exc)
            out.append(copy)
            continue
        if len(blob) > MAX_ASSET_BYTES or not ctype.startswith("image/"):
            out.append(copy)
            continue
        name = f"asset-{idx}.{_CTYPE_EXT.get(ctype, 'img')}"
        assets_dir = run_dir / "assets"
        assets_dir.mkdir(exist_ok=True)
        (assets_dir / name).write_bytes(blob)
        copy["local"] = name
        out.append(copy)
    data["assets"] = out


# ------------------------------------------------------------- research flow


def do_research(question: str) -> dict:
    """Full research flow under the global semaphore.  Raises ResearchError."""
    if not _SEMAPHORE.acquire(timeout=SEM_WAIT_SECONDS):
        raise ResearchError("another research is already running", kind="busy")
    started = time.monotonic()
    rid = f"dr-{int(time.time() * 1000)}"
    run_dir = STATE_DIR / rid
    view_key = secrets.token_urlsafe(18)
    meta = {
        "id": rid, "question": question, "created": _now_iso(), "status": "running",
        "model": MODEL_ID, "view_key": view_key,
    }
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        _write_meta(run_dir, meta)
        # Model lifecycle (cold start / idle unload) is fully managed by the
        # litellm stack; the runner talks to litellm only.
        outcome = drive_research(question, run_dir, deadline_seconds=DR_DEADLINE)
        report_path = run_dir / "report.json"
        data = json.loads(report_path.read_text(encoding="utf-8"))
        mirror_assets(run_dir, data)

        events_stats = report.derive_stats(run_dir / "events.jsonl")
        duration = time.monotonic() - started
        stats = {
            "searches": (events_stats or {}).get("searches", 0),
            "pages": (events_stats or {}).get("pages", 0),
            "shell_calls": (events_stats or {}).get("shell_calls", 0),
            "duration_s": round(duration, 1),
        }
        meta.update({
            "status": "ready", "duration_s": stats["duration_s"], "stats": stats,
            "sources": len(data.get("sources") or []),
            "charts": len(data.get("charts") or []),
            "repairs": outcome["repairs"],
        })
        html = report.render_report(data, meta)
        (run_dir / "report.html").write_text(html, encoding="utf-8")
        report_path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        _write_meta(run_dir, meta)

        html_url = _view_url(rid, view_key)
        markdown = report.build_markdown(data, html_url)
        log.info(
            "research ok id=%s repairs=%d sources=%d charts=%d duration=%.0fs",
            rid, outcome["repairs"], meta["sources"], meta["charts"], duration,
        )
        return {
            "report_id": rid, "html_url": html_url, "markdown": markdown,
            "sources": meta["sources"], "charts": meta["charts"],
            "repairs": outcome["repairs"], "stats": stats,
        }
    except ResearchError as exc:
        failure = {
            "id": rid, "question": question, "created": meta["created"],
            "status": "failed", "model": MODEL_ID, "view_key": view_key,
            "error": str(exc), "errors": exc.errors[:8],
        }
        _write_meta(run_dir, failure)
        log.error("research failed id=%s kind=%s: %s", rid, exc.kind, exc)
        raise
    except Exception as exc:
        _write_meta(run_dir, {**meta, "status": "failed", "error": f"internal: {exc}"})
        log.exception("research internal error id=%s", rid)
        raise ResearchError(f"internal error: {exc}", kind="internal") from exc
    finally:
        _SEMAPHORE.release()


# ------------------------------------------------------------- HTTP layer

PORT = _env_int("DR_PORT", 8300) or 8300

_ASSET_NAME_RE = re.compile(r"^asset-\d+\.(png|jpg|jpeg|gif|webp|svg|ico|img)$")


class Handler(BaseHTTPRequestHandler):
    server_version = "deep-research/1.0"
    timeout = 60

    def _send(self, status: int, body, *, content_type: str = "application/json") -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, status: int, html: str) -> None:
        self._send(status, html.encode("utf-8"), content_type="text/html; charset=utf-8")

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
        if length < 0 or length > MAX_BODY_BYTES:
            self._send(413 if length > MAX_BODY_BYTES else 400,
                       {"error": "invalid Content-Length"})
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

    # -- GET ---------------------------------------------------------------

    def do_GET(self):  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/health", "/healthz"):
            self._send(200, {"status": "ok", "backend": "opencode-runner"})
            return
        if path in ("/font-regular.ttf", "/font-bold.ttf"):
            name = ("jetbrains-nerd-mono-regular.ttf"
                    if path == "/font-regular.ttf" else "jetbrains-nerd-mono-bold.ttf")
            try:
                blob = (report.FONT_DIR / name).read_bytes()
            except OSError:
                self._send(404, {"error": "not found"})
                return
            self._send(200, blob, content_type="font/ttf")
            return
        if path in ("/reports", "/reports/"):
            query = urllib.parse.parse_qs(parsed.query)
            key = (query.get("k") or [""])[0]
            if not (self._authorized() or _valid_view_key(key)):
                self._send(401, {"error": "unauthorized"})
                return
            try:
                self._send_html(200, report.render_index(
                    [{**m, "view_url": _view_url(m["id"], m.get("view_key", ""))}
                     for m in _list_runs() if m.get("view_key")],
                    ttl_days=DR_TTL_DAYS,
                ))
            except Exception:
                log.exception("index render failed")
                self._send(500, {"error": "internal_error"})
            return
        if path.startswith("/reports/"):
            parts = [p for p in path[len("/reports/"):].split("/") if p]
            if not parts:
                self._send(404, {"error": "not found"})
                return
            rid = urllib.parse.unquote(parts[0])
            asset = None
            if len(parts) == 3 and parts[1] == "assets":
                asset = urllib.parse.unquote(parts[2])
            elif len(parts) != 1:
                self._send(404, {"error": "not found"})
                return
            query = urllib.parse.parse_qs(parsed.query)
            key = (query.get("k") or [""])[0]
            self._serve_report(rid, key, asset=asset)
            return
        self._send(404, {"error": "not found"})

    def _serve_report(self, rid: str, key: str, *, asset: str | None) -> None:
        run_dir = STATE_DIR / rid
        meta = _read_meta(run_dir)
        if meta is None or not rid.startswith("dr-") or "/" in rid or ".." in rid:
            self._send(404, {"error": "not found"})
            return
        expected = str(meta.get("view_key", ""))
        if not expected or not hmac.compare_digest(key.encode("utf-8"), expected.encode("utf-8")):
            self._send(404, {"error": "not found"})  # capability miss looks like absence
            return
        if asset is not None:
            if not _ASSET_NAME_RE.match(asset):
                self._send(404, {"error": "not found"})
                return
            file_path = run_dir / "assets" / asset
            try:
                blob = file_path.read_bytes()
            except OSError:
                self._send(404, {"error": "not found"})
                return
            ctype = {
                ".svg": "image/svg+xml", ".png": "image/png", ".gif": "image/gif",
                ".webp": "image/webp", ".ico": "image/x-icon",
            }.get(Path(asset).suffix, "image/jpeg")
            self._send(200, blob, content_type=ctype)
            return
        html_path = run_dir / "report.html"
        if not html_path.is_file():
            self._send(404, {"error": "report not available (run failed or still running)"})
            return
        try:
            self._send_html(200, html_path.read_text(encoding="utf-8"))
        except OSError:
            self._send(500, {"error": "internal_error"})

    # -- POST / DELETE -------------------------------------------------------

    def do_POST(self):  # noqa: N802
        if self.path not in ("/research",):
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            log.warning("rejected /research with bad/missing token")
            self._send(401, {"error": "unauthorized"})
            return
        payload = self._read_json()
        if payload is None:
            return
        question = payload.get("question")
        if not isinstance(question, str) or not question.strip():
            self._send(400, {"error": "missing 'question' string"})
            return
        question = question.strip()
        if len(question) > QUESTION_MAX:
            self._send(400, {"error": f"question too long (max {QUESTION_MAX} chars)"})
            return
        try:
            result = do_research(question)
        except ResearchError as exc:
            status = {"busy": 503, "deadline": 504, "validation": 502,
                      "agent": 502, "internal": 500}[exc.kind]
            body = {"error": f"research_failed: {exc.kind}", "detail": str(exc)}
            if exc.errors:
                body["errors"] = exc.errors
            self._send(status, body)
            return
        self._send(200, result)

    def do_DELETE(self):  # noqa: N802
        match = re.match(r"^/reports/([^/]+)$", urllib.parse.urlparse(self.path).path)
        if not match:
            self._send(404, {"error": "not found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        rid = urllib.parse.unquote(match.group(1))
        run_dir = STATE_DIR / rid
        if not rid.startswith("dr-") or "/" in rid or ".." in rid or not run_dir.is_dir():
            self._send(404, {"error": "not found"})
            return
        shutil.rmtree(run_dir, ignore_errors=True)
        log.info("report deleted: %s", rid)
        self._send(204, b"")

    _LOG_QUERY_RE = re.compile(r"\?[^\s\"]*")

    def log_message(self, fmt, *args):
        # Redact query strings: ?k= carries the per-run view key, which must
        # not outlive the run in docker logs (TTL only deletes the files).
        message = self._LOG_QUERY_RE.sub("?<redacted>", fmt % args)
        log.info("%s - %s", self.address_string(), message)


def _startup_missing() -> list[str]:
    missing = []
    if not RESEARCH_TOKEN:
        missing.append("DR_TOKEN / DR_TOKEN_FILE")
    if not (os.path.isfile(DR_BUN) and os.access(DR_BUN, os.X_OK)):
        missing.append(f"DR_BUN executable at {DR_BUN}")
    if not (RUNNER_DIR / "run.ts").is_file():
        missing.append(f"runner script at {RUNNER_DIR / 'run.ts'}")
    if not (report.TEMPLATE_DIR / "report.html").is_file():
        missing.append("templates/report.html")
    if not (report.TEMPLATE_DIR / "index.html").is_file():
        missing.append("templates/index.html")
    if not report.VENDOR_CHART_JS.is_file():
        missing.append("vendor/chart.umd.js")
    for font in ("jetbrains-nerd-mono-regular.ttf", "jetbrains-nerd-mono-bold.ttf"):
        if not (report.FONT_DIR / font).is_file():
            missing.append(f"vendor/fonts/{font}")
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        missing.append(f"state dir not writable: {STATE_DIR}")
    return missing


if __name__ == "__main__":
    missing = _startup_missing()
    if missing:
        log.error("Refusing to start: %s required", ", ".join(missing))
        sys.exit(1)
    threading.Thread(target=_sweeper_loop, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log.info(
        "deep-research listening on 0.0.0.0:%s (backend opencode-runner, deadline %.0fs)",
        PORT, DR_DEADLINE,
    )
    server.serve_forever()
