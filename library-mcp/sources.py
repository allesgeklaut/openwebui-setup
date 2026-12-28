"""Narrow read operations. Only operator configuration supplies backend addresses."""
import json
import math
import re
from contextlib import closing
from datetime import timedelta
from html import unescape
from io import BytesIO
from pathlib import PurePosixPath
from tempfile import NamedTemporaryFile, TemporaryFile
from urllib.parse import parse_qs, quote, unquote, urlsplit
from uuid import UUID
from xml.sax.saxutils import escape

import httpx
import pypdfium2 as pdfium
import requests
from anyio import BrokenWorkerProcess, fail_after, to_process, to_thread
from defusedxml.ElementTree import fromstring
from PIL import Image, ImageOps, UnidentifiedImageError, WebPImagePlugin
from youtube_transcript_api import YouTubeTranscriptApi
from youtube_transcript_api._errors import NoTranscriptFound, TranscriptsDisabled
from youtube_transcript_api._transcripts import TranscriptList

TEXT_TYPES = {".txt", ".md", ".csv", ".json"}
DOCUMENT_TYPES = {".pdf", ".docx", ".odt", ".xlsx", ".pptx", ".rtf"}
IMAGE_TYPES = {".jpg", ".jpeg", ".mpo", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
IMAGE_FORMATS = ("JPEG", "PNG", "WEBP", "GIF", "BMP", "TIFF")
TEXT_LIMIT = 10_000_000
DOCUMENT_LIMIT = 100_000_000
IMAGE_LIMIT = 50_000_000
EXTRACTED_LIMIT = 32_000_000
JPEG_PIXELS = 100_000_000
OTHER_IMAGE_PIXELS = 40_000_000
Image.MAX_IMAGE_PIXELS = JPEG_PIXELS
DOCUMENT_SIDE = 1280  # longest side of document views, in pixels; limits how much a vision model has to process
RENDER_TIMEOUT = 60
LARGE_TIMEOUT = httpx.Timeout(120, connect=10, pool=10)
PAPERLESS = "http://paperless-webserver-1:8000/api/documents/"
IMMICH = "http://immich-server:2283/api/"
FRESHRSS = "http://freshrss/api/greader.php"
IMMICH_VIEW_DENIED = "Immich API key needs the asset.view permission to show photo previews."
RSS_BATCH = 200
RSS_SCAN = 1000
RSS_STREAM_LIMIT = 40_000_000


class Unavailable(Exception):
    """Messages reach the caller: no backend details, only the user's own folder or feed names."""


async def fetch(method, url, *, limit=4_000_000, timeout=20, output=None, forbidden=None, **kwargs):
    headers = {"Accept-Encoding": "identity", **kwargs.pop("headers", {})}
    async with httpx.AsyncClient(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        async with client.stream(method, url, headers=headers, **kwargs) as result:
            if result.status_code == 403 and forbidden:
                raise Unavailable(forbidden)
            if not result.is_success:
                raise Unavailable(f"Service returned HTTP {result.status_code}. Check access and URL.")
            if result.headers.get("content-encoding", "identity").lower() != "identity":
                raise Unavailable("Service returned unexpected HTTP compression.")
            too_large = f"Response exceeds the {limit:,}-byte limit."
            length = result.headers.get("content-length", "")
            if length.isascii() and length.isdecimal() and int(length) > limit:
                raise Unavailable(too_large)
            buf = bytearray()
            size = 0
            async for chunk in result.aiter_bytes(65536):
                size += len(chunk)
                if size > limit:
                    raise Unavailable(too_large)
                if output is None:
                    buf.extend(chunk)
                else:
                    output.write(chunk)
            return buf if output is None else size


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
          <d:orderby/><d:limit><d:nresults>{limit + 1}</d:nresults></d:limit>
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
        if len(results) == limit:
            return {"entries": results, "truncated": True}
        results.append({"path": path, "folder": href.endswith("/") or
                        node.findtext(".//{DAV:}getcontenttype") == "httpd/unix-directory",
                        "modified": node.findtext(".//{DAV:}getlastmodified")})
    return {"entries": results, "truncated": False}


async def file_text(cfg, path, offset):
    url = dav_root(cfg) + dav_path(path)
    ext = PurePosixPath(path).suffix.lower()
    auth = (cfg["user"], cfg["password"])
    if ext in TEXT_TYPES:
        data = await fetch("GET", url, auth=auth, limit=TEXT_LIMIT, timeout=LARGE_TIMEOUT)
    elif ext in DOCUMENT_TYPES:
        with TemporaryFile() as file:
            size = await fetch("GET", url, auth=auth, limit=DOCUMENT_LIMIT, timeout=LARGE_TIMEOUT, output=file)
            file.seek(0)
            # Tika's PUT extracts text from its request body; it never writes to Nextcloud.
            data = await fetch("PUT", "http://tika:9998/tika", content=file_chunks(file),
                               limit=EXTRACTED_LIMIT, timeout=LARGE_TIMEOUT, headers={
                                   "Content-Length": str(size), "Accept": "text/plain",
                               })
    else:
        raise Unavailable("Unsupported file. Choose text, Markdown, CSV, JSON, PDF or an office document.")
    return await to_thread.run_sync(text_page, data, offset)


async def file_chunks(file):
    while chunk := file.read(65536):
        yield chunk


def text_page(data, offset):
    return page(data.decode("utf-8-sig", errors="replace").strip(), offset)


async def documents(cfg, query, limit, correspondent="", tag="", document_type="",
                    created_from=None, created_to=None):
    criteria = {key: value.strip() for key, value in {
        "query": query, "correspondent__name__iexact": correspondent,
        "tags__name__iexact": tag, "document_type__name__iexact": document_type,
    }.items() if value.strip()}
    if created_from and created_to and created_from > created_to:
        raise Unavailable("created_from must be on or before created_to.")
    if created_from:
        criteria["created__gte"] = created_from.isoformat()
    if created_to:
        criteria["created__lte"] = created_to.isoformat()
    if not criteria:
        raise Unavailable("Provide a search query or at least one Paperless filter.")
    data = await fetch("GET", PAPERLESS, headers={"Authorization": "Token " + cfg["token"]},
                       params={**criteria, "page_size": limit, "fields": "id,title,created"})
    response = json.loads(data)
    results = response["results"]
    return {"documents": [document_meta(cfg, d) for d in results[:limit]],
            "truncated": bool(response.get("next")) or len(results) > limit}


def document_meta(cfg, doc):
    doc_id = int(doc["id"])
    download = f'{cfg["url"]}/api/documents/{doc_id}/download/'
    return {"id": doc_id, "title": doc["title"][:300], "created": doc["created"],
            "url": f'{cfg["url"]}/documents/{doc_id}/details',
            "download_url": download, "original_download_url": download + "?original=true"}


async def document(cfg, doc_id, offset):
    data = await fetch("GET", f"{PAPERLESS}{doc_id}/",
                       headers={"Authorization": "Token " + cfg["token"]})
    doc = json.loads(data)
    return {**document_meta(cfg, doc), **page(doc.get("content") or "", offset)}


async def nextcloud_view(cfg, path, first, count):
    url = dav_root(cfg) + dav_path(path)
    ext = PurePosixPath(path).suffix.lower()
    if ext != ".pdf" and ext not in IMAGE_TYPES:
        raise Unavailable("Choose a PDF or a JPEG/MPO, PNG, WebP, GIF, BMP or TIFF image.")
    with NamedTemporaryFile() as file:
        await fetch("GET", url, auth=(cfg["user"], cfg["password"]), output=file,
                    limit=DOCUMENT_LIMIT if ext == ".pdf" else IMAGE_LIMIT, timeout=LARGE_TIMEOUT)
        file.flush()
        metadata, images = await render(render_pages, file.name, first, count, ext == ".pdf")
    return {"path": path, **metadata}, images


async def paperless_view(cfg, doc_id, first, count):
    with NamedTemporaryFile() as file:
        await fetch("GET", f"{PAPERLESS}{doc_id}/preview/", output=file,
                    headers={"Authorization": "Token " + cfg["token"]},
                    limit=DOCUMENT_LIMIT, timeout=LARGE_TIMEOUT)
        file.seek(0)
        is_pdf = b"%PDF-" in file.read(1024)
        metadata, images = await render(render_pages, file.name, first, count, is_pdf)
    return {"document_id": doc_id, **metadata}, images


async def render(fn, *args):
    try:
        with fail_after(RENDER_TIMEOUT):
            return await to_process.run_sync(fn, *args, cancellable=True)
    except TimeoutError:
        raise Unavailable("Preview rendering timed out. Try a different file or fewer pages.") from None
    except BrokenWorkerProcess:
        raise Unavailable("The preview renderer stopped unexpectedly.") from None


def render_pages(path, first, count, is_pdf):
    if is_pdf:
        try:
            with pdfium.PdfDocument(path) as doc:
                total = len(doc)
                if first > total:
                    raise Unavailable("Page is past the end of the document.")
                end = min(first + count - 1, total)
                images = [render_pdf_page(doc, i) for i in range(first - 1, end)]
        except pdfium.PdfiumError:
            raise Unavailable("Could not render the PDF. It may be damaged or password-protected.") from None
    else:
        if first != 1:
            raise Unavailable("Image previews only have page 1.")
        total = end = 1
        images = [render_image(path, DOCUMENT_SIDE)]
    return {"page": first, "pages": len(images), "page_count": total,
            "next_page": end + 1 if end < total else None}, images


def render_pdf_page(doc, index):
    with closing(doc[index]) as pdf_page:
        width, height = pdf_page.get_size()
        if not all(math.isfinite(side) and 0 < side <= 14_400 for side in (width, height)):
            raise Unavailable("PDF page dimensions are outside the supported range.")
        with closing(pdf_page.render(scale=DOCUMENT_SIDE / max(width, height),
                                     fill_color=(255, 255, 255, 255))) as bitmap:
            with bitmap.to_pil() as image:
                return jpeg(image)


def render_image(path, longest):
    try:
        with open(path, "rb") as file:
            header = file.read(30)
            if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
                # Pillow allocates WebP canvases during open, before we see image.size.
                size = WebPImagePlugin._get_size(header)
                if size is None:
                    raise Unavailable("Could not decode a supported image.")
                check_image_size(size, OTHER_IMAGE_PIXELS)
            file.seek(0)
            with Image.open(file, formats=IMAGE_FORMATS) as image:
                is_jpeg = image.format in {"JPEG", "MPO"}
                check_image_size(image.size, JPEG_PIXELS if is_jpeg else OTHER_IMAGE_PIXELS)
                if is_jpeg:
                    # Square draft targets can leave wide or tall JPEGs decoding at full size.
                    scale = longest / max(image.size)
                    image.draft(None, tuple(max(1, int(side * scale)) for side in image.size))
                image.thumbnail((longest, longest), Image.Resampling.LANCZOS)
                ImageOps.exif_transpose(image, in_place=True)
                return jpeg(image)
    except Image.DecompressionBombError:
        raise Unavailable("Image exceeds the decoding limit (100 MP for JPEG/MPO, 40 MP for other formats).") from None
    except (UnidentifiedImageError, OSError, ValueError):
        raise Unavailable("Could not decode a supported image.") from None


def check_image_size(size, max_pixels):
    if math.prod(size) > max_pixels:
        raise Unavailable(f"Image exceeds the {max_pixels // 1_000_000}-megapixel decoding limit.")


def jpeg(image):
    if image.has_transparency_data:
        with image.convert("RGBA") as rgba, Image.new("RGB", image.size, "white") as rgb:
            with rgba.getchannel("A") as alpha:
                rgb.paste(rgba, mask=alpha)
            return encode_jpeg(rgb)
    with image.convert("RGB") as rgb:
        return encode_jpeg(rgb)


def encode_jpeg(image):
    with BytesIO() as data:
        image.save(data, format="JPEG", quality=82)
        return data.getvalue()


async def freshrss_login(cfg):
    login = await fetch("POST", FRESHRSS + "/accounts/ClientLogin", limit=8192,
                        data={"Email": cfg["user"], "Passwd": cfg["password"]})
    token = next((line[5:] for line in login.decode().splitlines() if line.startswith("Auth=")), "")
    if not token:
        raise Unavailable("FreshRSS API login failed.")
    return {"Authorization": "GoogleLogin auth=" + token}


async def freshrss_subscriptions(headers):
    data = await fetch("GET", FRESHRSS + "/reader/api/0/subscription/list",
                       headers=headers, params={"output": "json"})
    return json.loads(data)["subscriptions"]


async def feeds(cfg):
    folders = []
    for sub in await freshrss_subscriptions(await freshrss_login(cfg)):
        for category in sub.get("categories", []):
            name = category.get("label", "")
            folder = next((f for f in folders if f["name"] == name), None)
            if folder is None:
                folder = {"name": name, "feeds": []}
                folders.append(folder)
            folder["feeds"].append(sub.get("title", ""))
    return {"folders": folders}


def name_list(names, cap=10):
    more = len(names) - cap
    return ", ".join(names[:cap]) + (f" and {more} more" if more > 0 else "")


def freshrss_folder(subscriptions, name):
    folders = []
    for sub in subscriptions:
        for category in sub.get("categories", []):
            label = category.get("label", "")
            if label not in folders:
                folders.append(label)
    real = next((f for f in folders if f.casefold() == name.casefold()), None)
    if real is None:
        raise Unavailable(f"Unknown folder. Folders: {name_list(folders) or 'none'}")
    # FreshRSS splits the decoded path on "/". Other characters round-trip.
    if "/" in real:
        raise Unavailable(f'Folder "{real}" cannot be addressed through the FreshRSS API path.')
    return real


def freshrss_feed(subscriptions, name):
    exact = [s for s in subscriptions if s.get("title", "").casefold() == name.casefold()]
    if len(exact) != 1:
        partial = [s for s in subscriptions if name.casefold() in s.get("title", "").casefold()]
        if len(partial) > 1:
            raise Unavailable(f'Ambiguous feed. Matches: {name_list([s.get("title", "") for s in partial])}')
        if not partial:
            raise Unavailable(f"Unknown feed. Feeds: {name_list([s.get('title', '') for s in subscriptions]) or 'none'}")
        exact = partial
    return exact[0]


def freshrss_continuation(item):
    _, _, digits = item.get("id", "").rpartition("/")
    if not re.fullmatch("[0-9a-f]+", digits, re.IGNORECASE):
        raise Unavailable("FreshRSS returned an unexpected item id.")
    return str(int(digits, 16))


async def articles(cfg, topic, limit, folder="", feed="", include_read=False, continuation=""):
    if continuation and not (continuation.isascii() and continuation.isdecimal()):
        raise Unavailable("continuation must be the decimal number from an earlier response.")
    headers = await freshrss_login(cfg)
    stream = FRESHRSS + "/reader/api/0/stream/contents/user/-/state/com.google/reading-list"
    if folder or feed:
        subscriptions = await freshrss_subscriptions(headers)
        real = freshrss_folder(subscriptions, folder) if folder else ""
        if real:
            subscriptions = [s for s in subscriptions
                             if real in [c.get("label", "") for c in s.get("categories", [])]]
        sub = freshrss_feed(subscriptions, feed) if feed else None
        if sub:
            stream = FRESHRSS + "/reader/api/0/stream/contents/" + sub["id"]
        elif real:
            stream = FRESHRSS + "/reader/api/0/stream/contents/user/-/label/" + quote(real, safe="")
    topic = topic.casefold()
    cont, items, scanned = continuation or None, [], 0
    while scanned < RSS_SCAN:
        params = {"n": RSS_BATCH, "output": "json"}
        if not include_read:
            params["xt"] = "user/-/state/com.google/read"
        if cont:
            params["c"] = cont
        data = await fetch("GET", stream, headers=headers, params=params, limit=RSS_STREAM_LIMIT)
        batch = json.loads(data).get("items", [])
        if not batch:
            return {"articles": items, "truncated": False, "continuation": None}
        for index, x in enumerate(batch):
            scanned += 1
            cont = freshrss_continuation(x)
            read = any(c.endswith("/state/com.google/read") for c in x.get("categories", []))
            if read and not include_read:
                continue
            body = (x.get("summary") or x.get("content") or {}).get("content", "")
            text = " ".join(unescape(re.sub("<[^>]*>", " ", body)).split())
            title = x.get("title", "")[:300]
            source = x.get("origin", {}).get("title", "")
            if topic and topic not in (title + " " + text + " " + source).casefold():
                continue
            link = next((a["href"] for a in x.get("alternate", [])
                         if a.get("href", "").startswith(("https://", "http://"))), None)
            items.append({"title": title, "published": x.get("published"), "url": link,
                          "source": source, "excerpt": text[:1500], "read": read})
            if len(items) == limit:
                break
        ended = len(batch) < RSS_BATCH and (len(items) < limit or index == len(batch) - 1)
        if ended:
            return {"articles": items, "truncated": False, "continuation": None}
        if len(items) == limit:
            return {"articles": items, "truncated": True, "continuation": cont}
    return {"articles": items, "truncated": True, "continuation": cont}


async def photos(cfg, start, end, city, country, limit, query=""):
    filters = {"type": {"eq": "IMAGE"}}
    if start and end and start > end:
        raise Unavailable("Start must precede end.")
    times = {}
    if start:
        times["gte"] = start.isoformat() + "T00:00:00Z"
    if end and end != end.max:
        times["lt"] = (end + timedelta(days=1)).isoformat() + "T00:00:00Z"
    if times:
        filters["takenAt"] = times
    for name, value in (("city", city), ("country", country)):
        if value:
            filters[name] = {"eq": value}
    params = {"size": limit, "filter": filters, "withExif": True}
    query = query.strip()
    if query:
        params["query"] = query
    operation = "smart" if query else "metadata"
    data = await fetch("POST", f"{IMMICH}search/{operation}",
                       headers={"x-api-key": cfg["token"]}, json=params)
    assets = json.loads(data)["assets"]
    items = assets["items"]
    matches = []
    for item in items[:limit]:
        exif = item.get("exifInfo") or {}
        ident = str(UUID(item["id"]))
        matches.append({"id": ident, "url": cfg["url"] + "/photos/" + ident,
                        "taken": item.get("fileCreatedAt"), "city": exif.get("city"),
                        "country": exif.get("country")})
    return {"photos": matches,
            "truncated": bool(assets.get("nextCursor") or assets.get("nextPage")) or len(items) > limit}


async def immich_view(cfg, photo_ids):
    images = []
    for ident in photo_ids:
        with NamedTemporaryFile() as file:
            await fetch("GET", f"{IMMICH}assets/{ident}/thumbnail",
                        headers={"x-api-key": cfg["token"]}, params={"size": "preview"},
                        output=file, limit=16_000_000, timeout=LARGE_TIMEOUT, forbidden=IMMICH_VIEW_DENIED)
            file.flush()
            images.append(await render(render_image, file.name, 1024))
    return {"photo_ids": [str(ident) for ident in photo_ids]}, images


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


def original_language(data):
    """The spoken language. YouTube lists automatically dubbed tracks alphabetically, so order says nothing."""
    captions = data.get("captionTracks", [])
    audio = data.get("audioTracks") or [{}]
    # Audio track ids end in ".4" for the original and ".10" for automatic dubs.
    original = next((a["audioTrackId"] for a in audio if a.get("audioTrackId", "").endswith(".4")), "")
    if original:
        return original.rsplit(".", 1)[0]
    generated = [t["languageCode"] for t in captions if t.get("kind") == "asr"]
    if len(generated) == 1:
        return generated[0]
    index = data.get("defaultAudioTrackIndex") or 0
    default = audio[index] if index < len(audio) else {}
    if default.get("audioTrackId"):
        return default["audioTrackId"].rsplit(".", 1)[0]
    caption = default.get("defaultCaptionTrackIndex")
    return captions[caption]["languageCode"] if caption is not None and caption < len(captions) else ""


def choose_track(tracks, language):
    """Same language in any region; hand-written captions before generated ones."""
    wanted = language.casefold()
    base = wanted.split("-")[0]
    matches = [t for t in tracks if base and t.language_code.casefold().split("-")[0] == base]
    return min(matches, key=lambda t: (t.is_generated, t.language_code.casefold() != wanted), default=None)


def captions(video, language, offset):
    ident = video_id(video)
    try:
        with CaptionSession() as session:
            session.trust_env = False
            # list() drops the audio track data needed to find the original language.
            data = YouTubeTranscriptApi(http_client=session)._fetcher._fetch_captions_json(ident)
            tracks = list(TranscriptList.build(session, ident, data))
            if language:
                track = choose_track(tracks, language)
            else:
                track = next(filter(None, (choose_track(tracks, code)
                                           for code in (original_language(data), "en", "de"))), None)
                track = track or next(iter(tracks), None)
            if track is None:
                raise Unavailable("No public captions available for that video or language.")
            transcript = track.fetch()
    except Unavailable:
        raise
    except (NoTranscriptFound, TranscriptsDisabled):
        raise Unavailable("No public captions available for that video or language.") from None
    except Exception:
        raise Unavailable("YouTube could not serve captions. The video or this server's IP may be restricted.") from None
    text = "\n".join(f"[{int(s.start)}s] {s.text}" for s in transcript)
    return {"language": track.language_code, "video": ident, **page(text, offset)}
