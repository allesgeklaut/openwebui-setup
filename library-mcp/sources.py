"""Narrow read operations. Only operator configuration supplies backend addresses."""
import json
import re
from datetime import timedelta
from html import unescape
from urllib.parse import parse_qs, quote, unquote, urlsplit
from uuid import UUID
from xml.sax.saxutils import escape

import httpx
import requests
from defusedxml.ElementTree import fromstring
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import NoTranscriptFound, TranscriptsDisabled


class Unavailable(Exception):
    """Only fixed, non-sensitive messages may be exposed to the caller."""


async def fetch(method, url, *, limit=4_000_000, **kwargs):
    async with httpx.AsyncClient(timeout=20, trust_env=False, follow_redirects=False) as client:
        async with client.stream(method, url, **kwargs) as result:
            if not result.is_success:
                raise Unavailable(f"Service returned HTTP {result.status_code}. Check access and URL.")
            buf = bytearray()
            async for chunk in result.aiter_bytes(65536):
                if len(buf) + len(chunk) > limit:
                    raise Unavailable("Response too large. Narrow the request.")
                buf.extend(chunk)
            return bytes(buf)


def page(text, offset):
    end = offset + 12000
    return {"text": text[offset:end], "next_offset": end if end < len(text) else None}


def dav_path(value):
    value = value.strip("/")
    if not value:
        return ""
    if (any(p in ("", ".", "..") for p in value.split("/"))
            or "\\" in value or not value.isprintable() or re.search(r"%[\da-fA-F]{2}", value)):
        raise Unavailable("Use a plain path relative to the Nextcloud files folder.")
    return quote(value, safe="/")


def dav_root(cfg):
    return cfg["url"] + "/remote.php/dav/files/" + quote(cfg["user"], safe="") + "/"


async def files(cfg, folder, query, limit):
    root = dav_root(cfg)
    scope = root + dav_path(folder)
    props = "<d:prop><d:displayname/><d:getcontenttype/><d:getlastmodified/></d:prop>"
    if query:
        method, url = "SEARCH", cfg["url"] + "/remote.php/dav/"
        pattern = escape(query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))
        relative = "/files/" + cfg["user"] + "/" + folder.strip("/")
        xml = f"""<d:searchrequest xmlns:d="DAV:"><d:basicsearch>
          <d:select>{props}</d:select>
          <d:from><d:scope><d:href>{escape(relative.rstrip("/"))}</d:href>
          <d:depth>infinity</d:depth></d:scope></d:from>
          <d:where><d:like caseless="yes"><d:prop><d:displayname/></d:prop>
          <d:literal>%{pattern}%</d:literal></d:like></d:where>
          <d:orderby/><d:limit><d:nresults>{limit}</d:nresults></d:limit>
          </d:basicsearch></d:searchrequest>"""
    else:
        method, url = "PROPFIND", scope.rstrip("/") + "/"
        xml = f'<d:propfind xmlns:d="DAV:">{props}</d:propfind>'
    data = await fetch(method, url, auth=(cfg["user"], cfg["password"]),
                       headers={"Depth": "1", "Content-Type": "application/xml"}, content=xml.encode())
    prefix = unquote(urlsplit(root).path)
    results = []
    for node in fromstring(data).findall("{DAV:}response"):
        href = unquote(urlsplit(node.findtext("{DAV:}href", "")).path)
        if not href.startswith(prefix) or href.rstrip("/") == unquote(urlsplit(scope).path).rstrip("/"):
            continue
        path = href[len(prefix):].rstrip("/")
        if query and query.casefold() not in path.split("/")[-1].casefold():
            continue
        results.append({"path": path, "folder": href.endswith("/") or
                        node.findtext(".//{DAV:}getcontenttype") == "httpd/unix-directory",
                        "modified": node.findtext(".//{DAV:}getlastmodified")})
        if len(results) >= limit:
            break
    return {"entries": results}


async def file_text(cfg, path, offset):
    url = dav_root(cfg) + dav_path(path)
    ext = path.rsplit(".", 1)[-1].lower()
    if ext not in {"txt", "md", "csv", "json", "pdf", "docx", "odt", "xlsx", "pptx", "rtf"}:
        raise Unavailable("Unsupported file. Choose text, Markdown, CSV, JSON, PDF or an office document.")
    data = await fetch("GET", url, auth=(cfg["user"], cfg["password"]), limit=12_000_000)
    if ext not in {"txt", "md", "csv", "json"}:
        # Tika's PUT extracts text from the request body; it never writes to Nextcloud.
        data = await fetch("PUT", "http://tika:9998/tika", content=data,
                           headers={"Accept": "text/plain", "X-Tika-PDFOcrStrategy": "no_ocr"})
    return page(data.decode("utf-8-sig", errors="replace").strip(), offset)


async def documents(cfg, query, limit):
    data = await fetch("GET", "http://paperless-webserver-1:8000/api/documents/",
                       headers={"Authorization": "Token " + cfg["token"]},
                       params={"query": query, "page_size": limit, "fields": "id,title,created"})
    return {"documents": [document_meta(cfg, d) for d in json.loads(data)["results"][:limit]]}


def document_meta(cfg, doc):
    return {"id": int(doc["id"]), "title": doc["title"][:300], "created": doc["created"],
            "url": f'{cfg["url"]}/documents/{int(doc["id"])}/details'}


async def document(cfg, doc_id, offset):
    data = await fetch("GET", f"http://paperless-webserver-1:8000/api/documents/{doc_id}/",
                       headers={"Authorization": "Token " + cfg["token"]})
    doc = json.loads(data)
    return {**document_meta(cfg, doc), **page(doc.get("content") or "", offset)}


async def unread(cfg, topic, limit):
    base = "http://freshrss/api/greader.php"
    login = await fetch("POST", base + "/accounts/ClientLogin", limit=8192,
                        data={"Email": cfg["user"], "Passwd": cfg["password"]})
    token = next((line[5:] for line in login.decode().splitlines() if line.startswith("Auth=")), "")
    if not token:
        raise Unavailable("FreshRSS API login failed.")
    data = await fetch("GET", base + "/reader/api/0/stream/contents/user/-/state/com.google/reading-list",
                       headers={"Authorization": "GoogleLogin auth=" + token},
                       params={"xt": "user/-/state/com.google/read", "n": 50, "output": "json"})
    items = []
    for x in json.loads(data)["items"]:
        if any(c.endswith("/state/com.google/read") for c in x.get("categories", [])):
            continue
        body = (x.get("summary") or x.get("content") or {}).get("content", "")
        text = " ".join(unescape(re.sub("<[^>]*>", " ", body)).split())
        title = x.get("title", "")[:300]
        if topic.casefold() not in (title + " " + text).casefold():
            continue
        link = next((a["href"] for a in x.get("alternate", [])
                     if a.get("href", "").startswith(("https://", "http://"))), None)
        items.append({"title": title, "published": x.get("published"), "url": link,
                      "source": x.get("origin", {}).get("title", ""), "excerpt": text[:1500]})
        if len(items) >= limit:
            break
    return {"articles": items}


async def photos(cfg, start, end, city, country, limit):
    filters = {"type": {"eq": "IMAGE"}}
    if start and end and start > end:
        raise Unavailable("Start must precede end.")
    if start or end:
        times = {}
        if start:
            times["gte"] = start.isoformat() + "T00:00:00Z"
        if end:
            times["lt"] = (end + timedelta(days=1)).isoformat() + "T00:00:00Z"
        filters["takenAt"] = times
    for name, value in (("city", city), ("country", country)):
        if value:
            filters[name] = {"eq": value}
    data = await fetch("POST", "http://immich-server:2283/api/search/metadata",
                       headers={"x-api-key": cfg["token"]},
                       json={"size": limit, "filter": filters, "withExif": True})
    matches = []
    for item in json.loads(data)["assets"]["items"][:limit]:
        exif = item.get("exifInfo") or {}
        matches.append({"url": cfg["url"] + "/photos/" + str(UUID(item["id"])),
                        "taken": item.get("fileCreatedAt"), "city": exif.get("city"),
                        "country": exif.get("country")})
    return {"photos": matches}


def video_id(value):
    pattern = r"[\w-]{11}"
    if re.fullmatch(pattern, value, re.ASCII):
        return value
    parsed = urlsplit(value)
    parts = parsed.path.strip("/").split("/")
    candidate = ""
    if parsed.hostname == "youtu.be" and len(parts) == 1:
        candidate = parts[0]
    elif parsed.hostname in {"www.youtube.com", "youtube.com", "m.youtube.com"}:
        if parts == ["watch"]:
            candidate = parse_qs(parsed.query).get("v", [""])[0]
        elif len(parts) == 2 and parts[0] in {"shorts", "live", "embed"}:
            candidate = parts[1]
    if parsed.scheme != "https" or not re.fullmatch(pattern, candidate, re.ASCII):
        raise Unavailable("Expected a YouTube video ID or HTTPS video link.")
    return candidate


class CaptionSession(requests.Session):
    def send(self, request, **kwargs):
        url = urlsplit(request.url)
        if url.scheme != "https" or url.hostname not in {"www.youtube.com", "youtube.com", "youtubei.googleapis.com"}:
            raise Unavailable("Unexpected caption service address.")
        kwargs["timeout"] = 12
        return super().send(request, **kwargs)


def captions(video, language, offset):
    ident = video_id(video)
    try:
        with CaptionSession() as session:
            session.trust_env = False
            tracks = YouTubeTranscriptApi(http_client=session).list(ident)
            track = tracks.find_transcript([language]) if language else next(iter(tracks))
            transcript = track.fetch()
    except (NoTranscriptFound, TranscriptsDisabled, StopIteration):
        raise Unavailable("No public captions available for that video or language.") from None
    except Exception:
        raise Unavailable("YouTube could not serve captions. The video or this server's IP may be restricted.") from None
    text = "\n".join(f"[{int(s.start)}s] {s.text}" for s in transcript)
    return {"language": track.language_code, "video": ident, **page(text, offset)}
