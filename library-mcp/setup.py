"""Run from the owner's terminal on the Open WebUI host, outside Agentbox."""
import argparse
import getpass
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
from urllib.parse import urlsplit


SECRETS = Path("/opt/secrets")
DIRECTORY = SECRETS / "library-mcp"
FILE = DIRECTORY / "library.json"
SERVICES = {
    "nextcloud": ("Nextcloud", "Browse, read and view files", 3),
    "paperless": ("Paperless", "Search, read OCR text and view document pages", 3),
    "freshrss": ("FreshRSS", "List feeds and find articles by topic, folder or feed", 2),
    "youtube": ("YouTube transcripts", "Fetch public captions", 1),
    "immich": ("Immich", "Search photos and view previews", 2),
}

# Deliberately exclude application login passwords, database credentials,
# WEBUI_SECRET_KEY, shared signing secrets and Cloudflare credentials.
SOURCES = {
    "nextcloud": (("NEXTCLOUD_APP_PASSWORD", "NC_APP_PASSWORD", "NEXTCLOUD_APP_TOKEN"),
                  ("app_password", "app-password")),
    "paperless": (("PAPERLESS_API_TOKEN", "PAPERLESS_TOKEN", "PAPERLESS_API_KEY",
                   "PAPERLESS_NGX_API_TOKEN"), ("api_token", "api_key", "token", "key")),
    "freshrss": (("FRESHRSS_API_PASSWORD", "FRESHRSS_API_PASS", "FRESH_RSS_API_PASSWORD"),
                 ("api_password", "api-password")),
    "immich": (("IMMICH_API_KEY", "IMMICH_API_TOKEN"), ("api_key", "api_token", "key", "token")),
    "webui": (("OPEN_WEBUI_API_KEY", "OPENWEBUI_API_KEY", "WEBUI_API_KEY"), ("api_key",)),
}


def existing(name):
    variables, suffixes = SOURCES[name]
    roots = [name]
    if name == "webui":
        roots += ["open-webui", "openwebui"]
    if name == "paperless":
        roots.append("paperless-ngx")
    for root in roots:
        for suffix in suffixes:
            for path in (SECRETS / f"{root}.{suffix}", SECRETS / f"{root}-{suffix}",
                         SECRETS / root / suffix, SECRETS / f"{root}-mcp" / suffix):
                if path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(SECRETS):
                    yield path, None
        path = SECRETS / f"{root}.env"
        if not path.is_file() or path.is_symlink() or not os.access(path, os.R_OK):
            continue
        for line in path.read_text().splitlines():
            key, eq, _ = line.strip().removeprefix("export ").partition("=")
            if eq and key.strip() in variables:
                    yield path, key.strip()


def show_sources():
    # Show names only. A matching filename alone says nothing about the
    # permission scope or whether a password belongs to the service database.
    for name in SOURCES:
        names = [str(p) + (":" + key if key else "") for p, key in existing(name)]
        print(name + ":", ", ".join(names) or "no matching API credential found")
    print("Other possible locations (names only; check locally):")
    for p in sorted(SECRETS.iterdir()):
        if not re.search(r"paperless|immich|nextcloud|fresh[-_]?rss|web[-_]?ui|^nc[._-]", p.name, re.I):
            continue
        if p.is_symlink() or not p.name.isprintable():
            continue
        print(" ", p.name)
        if p.is_dir():
            if os.access(p, os.R_OK | os.X_OK):
                for child in sorted(p.iterdir()):
                    if child.is_file() and child.name.isprintable():
                        print("   ", child.name)
        elif p.is_file() and p.suffix == ".env" and os.access(p, os.R_OK):
            for key in re.findall(r"(?m)^[ \t]*(?:export[ \t]+)?([A-Za-z_][A-Za-z_0-9]*)[ \t]*=", p.read_text()):
                if re.search(r"TOKEN|KEY|PASS|USER|URL", key, re.I):
                    print("   ", key)


def local_secret(name, label):
    for path, key in existing(name):
        source = str(path) + (f":{key}" if key else "")
        if input(f"Reuse {source} for {label}? [y/N] ").strip().lower() not in ("y", "yes"):
            continue
        try:
            value = path.read_text().strip()
            if key:
                matches = re.findall(rf"(?m)^[ \t]*(?:export[ \t]+)?{key}[ \t]*=([^\r\n]*)", value)
                value = matches[0].strip() if len(matches) == 1 else ""
                if value.startswith(("'", '"')) and value[0] == value[-1]:
                    value = value[1:-1]
                elif " " in value or "$" in value or "\\" in value:
                    value = ""
            if value and value.isprintable() and len(value) <= 4096 and "${" not in value:
                return value
        except (OSError, UnicodeError):
            pass
        print("Cannot safely read that entry. Use a single-line service credential.")
    return ask(label, True)


def ask(label, hidden=False):
    value = (getpass.getpass if hidden else input)(label + ": ").strip()
    if not value or not value.isprintable():
        raise SystemExit(f"Missing or invalid {label}.")
    return value


def credentials(name):
    cfg = {"bearer": secrets.token_hex(32)}
    if name in ("nextcloud", "paperless", "immich"):
        label = "Nextcloud HTTPS base URL" if name == "nextcloud" else SERVICES[name][0] + " browser URL (base)"
        url = ask(label).rstrip("/")
        parsed = urlsplit(url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
                or parsed.query or parsed.fragment or "\\" in url
                or (name == "nextcloud" and (parsed.scheme != "https" or "/remote.php" in url))):
            raise SystemExit("Use the base URL without credentials, query, fragment or WebDAV suffix.")
        cfg["url"] = url
    if name in ("nextcloud", "freshrss"):
        cfg["user"] = ask(SERVICES[name][0] + " username")
        if "/" in cfg["user"] or cfg["user"] in (".", ".."):
            raise SystemExit("Invalid username")
        label = "Nextcloud app password" if name == "nextcloud" else "FreshRSS API password"
        cfg["password"] = local_secret(name, label)
    if name in ("paperless", "immich"):
        if name == "immich":
            print("Immich key permissions: asset.read for search, asset.view for previews.")
        cfg["token"] = local_secret(name, SERVICES[name][0] + " API token")
    return cfg


def save(config):
    DIRECTORY.mkdir(mode=0o700, exist_ok=True)
    if DIRECTORY.is_symlink() or DIRECTORY.stat().st_uid != os.getuid():
        raise SystemExit("Check ownership of " + str(DIRECTORY))
    DIRECTORY.chmod(0o700)
    with tempfile.NamedTemporaryFile("w", dir=DIRECTORY, delete=False) as tmp:
        json.dump(config, tmp)
    os.replace(tmp.name, FILE)


def connection(name, cfg, owner):
    title, description, _ = SERVICES[name]
    return {
        "type": "mcp", "url": f"http://library-mcp:8000/{name}/mcp", "path": "",
        "auth_type": "bearer", "key": cfg["bearer"], "headers": {}, "forward_cookies": False,
        "config": {"enable": True, "access_grants": [
            {"principal_type": "user", "principal_id": owner, "permission": "read"}
        ]},
        "info": {"id": "library_" + name, "name": title, "description": description + " (read only)"},
    }


def register(config, *, login=False):
    token = None

    def api(path, body=None):
        client = http.client.HTTPConnection("127.0.0.1", 3001, timeout=60)
        try:
            headers = {"Content-Type": "application/json"}
            if token:
                headers["Authorization"] = "Bearer " + token
            client.request("GET" if body is None else "POST", "/api/v1/" + path,
                           None if body is None else json.dumps(body), headers)
            response = client.getresponse()
            if response.status != 200:
                raise SystemExit(f"Open WebUI {path}: HTTP {response.status}. Check admin access and the container.")
            return json.load(response)
        finally:
            client.close()

    if not login:
        token = local_secret("webui", "Open WebUI admin API key or session token (used locally once)")
        return register_connections(config, api)

    session = api("auths/signin", {"email": ask("Open WebUI admin email"),
                                    "password": getpass.getpass("Open WebUI password: ")})
    token = session.get("token")
    if not token:
        raise SystemExit("No API session issued. Use the Open WebUI interface if MFA or SSO is required.")
    try:
        if session.get("role") != "admin":
            raise SystemExit("Administrator access required.")
        register_connections(config, api)
    finally:
        try:
            api("auths/signout", {})
        except (SystemExit, OSError, ValueError, http.client.HTTPException):
            print("Could not confirm sign-out. Revoke this API client session in Open WebUI.")


def register_connections(config, api):
    admins = api("users/?role=admin")
    if admins.get("total") != 1 or len(admins["users"]) != 1 or admins["users"][0]["role"] != "admin":
        raise SystemExit("Expected a single administrator. Configure access in Open WebUI manually.")
    user = admins["users"][0]
    path = "configs/connectors"
    original = api(path)
    existing = original["TOOL_SERVER_CONNECTIONS"]
    merged = existing.copy()
    for name, cfg in config.items():
        entry = connection(name, cfg, user["id"])
        result = api(path + "/verify", entry)
        if not result.get("status") or len(result.get("specs", [])) != SERVICES[name][2]:
            raise SystemExit("Unexpected MCP tool discovery response for " + name)
        print("Open WebUI verified tool discovery:", name)
        matches = [i for i, x in enumerate(existing)
                   if (x.get("info") or {}).get("id") == entry["info"]["id"] or x.get("url") == entry["url"]]
        if matches:
            old = existing[matches[0]]
            if (len(matches) != 1 or old["url"] != entry["url"] or old.get("type") != "mcp"
                    or old.get("auth_type") != "bearer" or not (old.get("config") or {}).get("enable")
                    or (old.get("info") or {}).get("id") != entry["info"]["id"]
                    or (old.get("config") or {}).get("access_grants") != entry["config"]["access_grants"]):
                raise SystemExit(f"Existing connection conflict: {name}. Review in Admin Settings.")
            merged[matches[0]] = {**old, "key": entry["key"]}
        else:
            merged.append(entry)
    if merged != existing:
        if api(path) != original:
            raise SystemExit("Connector settings changed concurrently; run register again.")
        api(path, {"TOOL_SERVER_CONNECTIONS": merged})
    saved = api(path)["TOOL_SERVER_CONNECTIONS"]
    for name in config:
        entry = connection(name, config[name], user["id"])
        if not any(x["url"] == entry["url"] and x.get("key") == entry["key"]
                   and x.get("config", {}).get("access_grants") == entry["config"]["access_grants"]
                   and x["config"].get("enable") for x in saved):
            raise SystemExit(f"Verify {name} is enabled and private in Admin Settings.")
    print("Verified private connectors:", ", ".join(config))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["sources", "configure", "register"])
    parser.add_argument("--login", action="store_true", help="Register using a temporary local Open WebUI login")
    parser.add_argument("services", nargs="*", help="Configure only these services; default: all missing")
    args = parser.parse_args()
    if os.getenv("AGENTBOX") or not sys.stdin.isatty() or os.getuid() != 1000:
        raise SystemExit("Run interactively as the host owner (uid 1000), outside Agentbox, without sudo.")
    if args.action == "sources":
        show_sources()
        return
    config = json.loads(FILE.read_text()) if FILE.exists() else {}
    if args.action == "register":
        if args.services or not config:
            raise SystemExit("Configure first, then run register without service arguments.")
        register(config, login=args.login)
        return
    if set(args.services) - SERVICES.keys():
        raise SystemExit("Valid services: " + ", ".join(SERVICES))
    for name in args.services or [s for s in SERVICES if s not in config]:
        print("Configuring", name)
        new = credentials(name)
        if name in config:
            new["bearer"] = config[name]["bearer"]
        config[name] = new
        save(config)
    print("Configured:", ", ".join(config))


if __name__ == "__main__":
    main()
