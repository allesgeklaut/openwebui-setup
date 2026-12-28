import asyncio
import base64
import json
import os
import re
import time
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pypdfium2 as pdfium
import pytest
from PIL import Image

import server
import setup
import sources


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def cfg():
    return {name: {"bearer": str(i) * 64, "url": "https://cloud.example", "user": "reader",
                   "password": "example", "token": "example"}
            for i, name in enumerate(setup.SERVICES)}


@pytest.fixture
async def client(cfg):
    app = server.build(cfg)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://library-mcp:8000",
        headers={"Accept": "application/json, text/event-stream"},
    ) as c:
        yield c


async def test_all_connections(client, cfg):
    for name, options in cfg.items():
        conn = setup.connection(name, options, "owner")
        assert conn["config"]["access_grants"] == [
            {"principal_type": "user", "principal_id": "owner", "permission": "read"}
        ]
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        for token in ("", "Bearer " + "f" * 64, "Bearer " + cfg["youtube" if name != "youtube" else "immich"]["bearer"]):
            r = await client.post(conn["url"], headers={"Authorization": token}, json=req)
            assert r.status_code == 401
        headers = {"Authorization": "Bearer " + conn["key"]}
        init = await client.post(conn["url"], headers=headers, json={
            "jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}},
        })
        assert init.json()["result"]["serverInfo"]["name"] == name
        r = await client.post(conn["url"], headers=headers, json=req)
        tools = r.json()["result"]["tools"]
        assert len(tools) == setup.SERVICES[name][2]
        assert all(t["annotations"]["readOnlyHint"] and t["name"].startswith(name + "_") for t in tools)
        assert options["bearer"] not in r.text


async def test_reject_invalid_bounds_and_hide_backend_errors(client, cfg, monkeypatch):
    mock = AsyncMock(side_effect=RuntimeError("sensitive body"))
    monkeypatch.setattr(sources, "fetch", mock)
    for limit in [1000, 0, 5]:
        r = await client.post("/paperless/mcp", headers={"Authorization": "Bearer " + cfg["paperless"]["bearer"]},
                              json={"jsonrpc": "2.0", "method": "tools/call", "id": 2, "params": {
                                  "name": "paperless_search", "arguments": {"query": "foo", "limit": limit}}})
        assert "sensitive body" not in r.text
        if limit != 5:
            assert r.json()["result"]["isError"]
            mock.assert_not_awaited()
        else:
            assert "Could not read" in r.text
            mock.assert_awaited_once()


@pytest.mark.parametrize("bad", ["../private", "dir/../secret", "%2e%2e/file", "test\\x", "dir//x", "a\nb"])
def test_dav_paths(bad):
    with pytest.raises(sources.Unavailable):
        sources.dav_path(bad)


async def test_nextcloud(cfg, monkeypatch):
    dav = b"""<d:multistatus xmlns:d="DAV:">
    <d:response><d:href>/remote.php/dav/files/reader/In/</d:href></d:response>
    <d:response><d:href>/remote.php/dav/files/reader/In/A%26B.pdf</d:href></d:response>
    <d:response><d:href>/remote.php/dav/files/other/private</d:href></d:response>
    </d:multistatus>"""
    async def backend(method, url, **kwargs):
        if method in {"SEARCH", "PROPFIND"}:
            return dav
        if method == "GET":
            kwargs["output"].write(b"PDF data")
            return 8
        assert b"".join([chunk async for chunk in kwargs["content"]]) == b"PDF data"
        assert kwargs["headers"]["Content-Length"] == "8"
        return b"a" * 12001

    fetch = AsyncMock(side_effect=backend)
    monkeypatch.setattr(sources, "fetch", fetch)
    nc = cfg["nextcloud"]
    for query in ("", "A&B"):
        listing = await sources.files(nc, "In", query, 10)
        assert [x["path"] for x in listing["entries"]] == ["In/A&B.pdf"]
        assert listing["truncated"] is False
    assert b"<d:href>/files/reader/In</d:href>" in fetch.await_args.kwargs["content"]
    assert b"A&amp;B" in fetch.await_args.kwargs["content"]
    assert (await sources.file_text(nc, "In/A&B.pdf", 12000))["text"] == "a"
    assert [c.args[0] for c in fetch.await_args_list] == ["PROPFIND", "SEARCH", "GET", "PUT"]
    assert fetch.await_args.args[1] == "http://tika:9998/tika"
    assert "auth" not in fetch.await_args.kwargs
    assert fetch.await_args_list[2].kwargs["limit"] == 100_000_000
    assert fetch.await_args.kwargs["limit"] == 32_000_000


@pytest.mark.parametrize("query", ["", "match"])
async def test_nextcloud_files_truncation_and_limit(client, cfg, monkeypatch, query):
    def response(paths):
        prefix = "/remote.php/dav/files/reader/In/"
        entries = "".join(f"<response><href>{prefix}{path}</href></response>" for path in paths)
        return f'<multistatus xmlns="DAV:">{entries}</multistatus>'.encode()

    paths = [""] + [f"match{i}.txt" for i in range(100)]
    fetch = AsyncMock(side_effect=[response(paths), response(paths + ["match100.txt"])])
    monkeypatch.setattr(sources, "fetch", fetch)
    for truncated in (False, True):
        result = await tool_call(client, cfg, "nextcloud", "nextcloud_files", folder="In", query=query, limit=100)
        payload = json.loads(result["content"][0]["text"])
        assert len(payload["entries"]) == 100
        assert payload["truncated"] is truncated
        if query:
            assert b"<d:nresults>101</d:nresults>" in fetch.await_args.kwargs["content"]
    result = await tool_call(client, cfg, "nextcloud", "nextcloud_files", limit=101)
    assert result["isError"]
    assert fetch.await_count == 2


async def test_document_timeout_suggests_view(client, cfg, monkeypatch):
    monkeypatch.setattr(sources, "file_text", AsyncMock(side_effect=httpx.ReadTimeout("internal details")))
    for path in ("scan.PDF", "plain.txt"):
        result = await tool_call(client, cfg, "nextcloud", "nextcloud_read", path=path)
        error = json.loads(result["content"][0]["text"])["error"]
        assert "timed out" in error and "internal details" not in error
        assert ("nextcloud_view for selected pages" in error) == (path == "scan.PDF")


async def test_text_limit(cfg, monkeypatch):
    fetch = AsyncMock(return_value=b"a" * 12005)
    monkeypatch.setattr(sources, "fetch", fetch)
    assert await sources.file_text(cfg["nextcloud"], "report.CSV", 0) == {
        "text": "a" * 12000, "next_offset": 12000,
    }
    assert fetch.await_args.kwargs["limit"] == 10_000_000
    with pytest.raises(sources.Unavailable, match="Unsupported file"):
        await sources.file_text(cfg["nextcloud"], "photo.png", 0)
    fetch.assert_awaited_once()


class Chunks(httpx.AsyncByteStream):
    def __init__(self, size):
        self.size = size

    async def __aiter__(self):
        block = b"a" * 65536
        for _ in range(self.size // len(block)):
            yield block
        yield block[:self.size % len(block)]


def backend_transport(monkeypatch, handler):
    # Unlike MockTransport, this leaves streaming upload bodies unread for the handler.
    class Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return await handler(request)

    client_class = httpx.AsyncClient
    monkeypatch.setattr(sources.httpx, "AsyncClient",
                        lambda **kwargs: client_class(transport=Transport(), **kwargs))


async def test_full_size_document_and_large_offset(client, cfg, monkeypatch):
    async def backend(request):
        if request.method == "GET":
            return httpx.Response(200, stream=Chunks(100_000_000))
        assert request.url.host == "tika"
        assert request.headers["Content-Length"] == "100000000"
        sent = 0
        async for chunk in request.stream:
            assert len(chunk) <= 65536
            sent += len(chunk)
        assert sent == 100_000_000
        return httpx.Response(200, stream=Chunks(5_020_000))

    backend_transport(monkeypatch, backend)
    result = await tool_call(client, cfg, "nextcloud", "nextcloud_read", path="large.docx", offset=5_000_000)
    assert json.loads(result["content"][0]["text"]) == {"text": "a" * 12000, "next_offset": 5_012_000}


@pytest.mark.parametrize("ext,limit", [("txt", 10_000_000), ("pdf", 100_000_000), ("png", 50_000_000)])
async def test_nextcloud_rejects_oversize(cfg, monkeypatch, ext, limit):
    async def backend(request):
        assert request.method == "GET"
        return httpx.Response(200, headers={"Content-Length": str(limit + 1)}, stream=Chunks(0))

    backend_transport(monkeypatch, backend)
    nc = cfg["nextcloud"]
    with pytest.raises(sources.Unavailable, match=f"{limit:,}-byte limit"):
        if ext == "png":
            await sources.nextcloud_view(nc, f"sample.{ext}", 1, 1)
        else:
            await sources.file_text(nc, f"sample.{ext}", 0)


async def test_fetch_checks_stream_without_content_length(monkeypatch):
    async def backend(request):
        return httpx.Response(200, stream=Chunks(65537))

    backend_transport(monkeypatch, backend)
    assert len(await sources.fetch("GET", "http://example.test", limit=65537)) == 65537
    with pytest.raises(sources.Unavailable, match="65,536-byte limit"):
        await sources.fetch("GET", "http://example.test", limit=65536)


async def test_documents(cfg, monkeypatch):
    doc = {"id": 27, "title": "Bill", "created": "2026-01-02", "content": "private text"}
    fetch = AsyncMock(side_effect=[json.dumps({"results": [doc], "next": "https://internal/?page=2"}), json.dumps(doc)])
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await sources.documents(cfg["paperless"], "bill", 1)
    assert result["truncated"] is True
    meta = result["documents"][0]
    assert "content" not in meta
    assert meta["download_url"] == "https://cloud.example/api/documents/27/download/"
    assert meta["original_download_url"] == meta["download_url"] + "?original=true"
    assert await sources.document(cfg["paperless"], 27, 0) == {
        **meta, "text": "private text", "next_offset": None,
    }
    assert all(c.args[0] == "GET" for c in fetch.await_args_list)


async def test_document_search_filters(client, cfg, monkeypatch):
    fetch = AsyncMock(return_value=b'{"results":[],"next":null}')
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await tool_call(client, cfg, "paperless", "paperless_search", correspondent=" Office ",
                             tag="Tax", document_type="Letter", created_from="2025-01-01", created_to="2025-01-01")
    assert json.loads(result["content"][0]["text"]) == {"documents": [], "truncated": False}
    assert fetch.await_args.kwargs["params"] == {
        "correspondent__name__iexact": "Office", "tags__name__iexact": "Tax",
        "document_type__name__iexact": "Letter", "created__gte": "2025-01-01", "created__lte": "2025-01-01",
        "page_size": 10, "fields": "id,title,created",
    }
    for args, message in [
        ({"query": " "}, "at least one Paperless filter"),
        ({"created_from": "2025-01-02", "created_to": "2025-01-01"}, "on or before"),
    ]:
        result = await tool_call(client, cfg, "paperless", "paperless_search", **args)
        assert message in json.loads(result["content"][0]["text"])["error"]
    fetch.assert_awaited_once()


RSS_SUBSCRIPTIONS = json.dumps({"subscriptions": [
    {"id": "feed/11", "title": "Tech Daily", "categories": [{"id": "user/-/label/News", "label": "News"}]},
    {"id": "feed/22", "title": "Gaming Now", "categories": [{"id": "user/-/label/News", "label": "News"}]},
    {"id": "feed/33", "title": "Morning Now", "categories": [{"id": "user/-/label/News", "label": "News"}]},
    {"id": "feed/44", "title": "Cooking", "categories": [{"id": "user/-/label/Food", "label": "Food"}]},
    {"id": "feed/55", "title": "Café Review", "categories": [{"id": "user/-/label/My Café", "label": "My Café"}]},
    {"id": "feed/66", "title": "Deep Dive", "categories": [{"id": "user/-/label/Deep/Dives", "label": "Deep/Dives"}]},
]})


def rss_item(i, title=None, body="plain text", read=False, origin="Some Feed"):
    return {"id": f"tag:google.com,2005:reader/item/{i:016x}",
            "title": title or f"Item {i}", "categories": ["user/-/state/com.google/read"] if read else [],
            "summary": {"content": body}, "origin": {"title": origin}, "published": 1_700_000_000,
            "alternate": [{"href": f"https://example.org/{i}"}]}


def rss_backend(items):
    # Emulates FreshRSS: newest first, c=<decimal id> resumes after that entry, batches of 200.
    async def backend(method, url, **kwargs):
        if method == "POST":
            assert url.endswith("/accounts/ClientLogin")
            return b"Auth=example\n"
        assert method == "GET"
        if url.endswith("/subscription/list"):
            assert kwargs["params"] == {"output": "json"}
            return RSS_SUBSCRIPTIONS.encode()
        assert "/stream/contents/" in url and kwargs["limit"] == 40_000_000
        params = kwargs["params"]
        assert params["output"] == "json" and params["n"] == 200
        batch = items
        if "c" in params:
            assert params["c"].isdecimal()
            batch = [x for x in items if int(x["id"][-16:], 16) < int(params["c"])]
        return json.dumps({"items": batch[:200]}).encode()
    return backend


async def test_rss_feeds(cfg, monkeypatch):
    fetch = AsyncMock(side_effect=rss_backend([]))
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await sources.feeds(cfg["freshrss"])
    assert result == {"folders": [
        {"name": "News", "feeds": ["Tech Daily", "Gaming Now", "Morning Now"]},
        {"name": "Food", "feeds": ["Cooking"]},
        {"name": "My Café", "feeds": ["Café Review"]},
        {"name": "Deep/Dives", "feeds": ["Deep Dive"]},
    ]}
    assert "http" not in json.dumps(result)
    assert [c.args[0] for c in fetch.await_args_list] == ["POST", "GET"]


async def test_rss_folder_filter(cfg, monkeypatch):
    fetch = AsyncMock(side_effect=rss_backend([rss_item(3, "Hello world", origin="Café Review")]))
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await sources.articles(cfg["freshrss"], "hello", 5, folder="MY CAFÉ")
    assert [a["title"] for a in result["articles"]] == ["Hello world"]
    assert result["truncated"] is False and result["continuation"] is None
    stream = fetch.await_args_list[2]
    assert stream.args[1] == ("http://freshrss/api/greader.php/reader/api/0/stream/contents/"
                              "user/-/label/My%20Caf%C3%A9")


async def test_rss_unread_default_and_include_read(cfg, monkeypatch):
    items = [rss_item(3, "Third", read=True), rss_item(2, "Second", body="<p>Open source</p>"),
             rss_item(1, "First", read=True)]
    fetch = AsyncMock(side_effect=rss_backend(items))
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await sources.articles(cfg["freshrss"], "", 5)
    assert [(a["title"], a["read"], a["excerpt"]) for a in result["articles"]] == [("Second", False, "Open source")]
    first = fetch.await_args_list[1]
    assert first.args[1].endswith("/stream/contents/user/-/state/com.google/reading-list")
    assert first.kwargs["params"]["xt"].endswith("/read")
    result = await sources.articles(cfg["freshrss"], "", 5, include_read=True)
    assert [(a["title"], a["read"]) for a in result["articles"]] == [
        ("Third", True), ("Second", False), ("First", True)]
    assert "xt" not in fetch.await_args_list[3].kwargs["params"]
    assert [c.args[0] for c in fetch.await_args_list] == ["POST", "GET", "POST", "GET"]


async def test_rss_topic_matches_feed_name_and_ampersand_folder(cfg, monkeypatch):
    subs = {"subscriptions": [{"id": "feed/1", "title": "Clips", "categories": [{"label": "Q & A"}]}]}
    items = [rss_item(2, origin="Cooking Channel"), rss_item(1)]

    async def backend(method, url, **kwargs):
        if method == "POST":
            return b"Auth=example\n"
        return json.dumps(subs if url.endswith("/subscription/list") else {"items": items}).encode()

    fetch = AsyncMock(side_effect=backend)
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await sources.articles(cfg["freshrss"], "cooking", 5, folder="q & a")
    assert [a["source"] for a in result["articles"]] == ["Cooking Channel"]
    assert fetch.await_args.args[1].endswith("/stream/contents/user/-/label/Q%20%26%20A")


async def test_rss_feed_filter(cfg, monkeypatch):
    fetch = AsyncMock(side_effect=rss_backend([rss_item(1)]))
    monkeypatch.setattr(sources, "fetch", fetch)
    await sources.articles(cfg["freshrss"], "", 5, feed="tech")
    await sources.articles(cfg["freshrss"], "", 5, feed="COOKING")
    await sources.articles(cfg["freshrss"], "", 5, folder="News", feed="daily")
    streams = [c.args[1] for c in fetch.await_args_list if "/stream/contents/" in c.args[1]]
    assert streams == ["http://freshrss/api/greader.php/reader/api/0/stream/contents/feed/11",
                       "http://freshrss/api/greader.php/reader/api/0/stream/contents/feed/44",
                       "http://freshrss/api/greader.php/reader/api/0/stream/contents/feed/11"]


async def test_rss_name_errors(cfg, monkeypatch):
    fetch = AsyncMock(side_effect=rss_backend([]))
    monkeypatch.setattr(sources, "fetch", fetch)
    for kwargs, message in [
        ({"folder": "nope"}, "Unknown folder. Folders: News, Food, My Café, Deep/Dives"),
        ({"folder": "deep/dives"}, 'Folder "Deep/Dives" cannot be addressed'),
        ({"feed": "now"}, "Ambiguous feed. Matches: Gaming Now, Morning Now"),
        ({"feed": "zzz"}, "Unknown feed. Feeds: Tech Daily, Gaming Now, Morning Now, Cooking, Café Review, Deep Dive"),
        ({"folder": "News", "feed": "cooking"}, "Unknown feed. Feeds: Tech Daily, Gaming Now, Morning Now"),
    ]:
        with pytest.raises(sources.Unavailable, match=re.escape(message)):
            await sources.articles(cfg["freshrss"], "", 5, **kwargs)


@pytest.mark.parametrize("feed", ["daily", "dai"])
async def test_rss_folder_narrows_feed_match(cfg, monkeypatch, feed):
    subs = {"subscriptions": [{"id": "feed/1", "title": "Daily", "categories": [{"label": "Other"}]},
                              {"id": "feed/2", "title": "News Daily", "categories": [{"label": "News"}]}]}

    async def backend(method, url, **kwargs):
        if method == "POST":
            return b"Auth=example\n"
        return json.dumps(subs if url.endswith("/subscription/list") else {"items": []}).encode()

    fetch = AsyncMock(side_effect=backend)
    monkeypatch.setattr(sources, "fetch", fetch)
    await sources.articles(cfg["freshrss"], "", 5, folder="News", feed=feed)
    assert fetch.await_args.args[1].endswith("/stream/contents/feed/2")


async def test_rss_name_list_is_capped(cfg, monkeypatch):
    subs = {"subscriptions": [{"id": f"feed/{i}", "title": f"Feed {i:02}",
                               "categories": [{"label": "All"}]} for i in range(1, 13)]}

    async def backend(method, url, **kwargs):
        if method == "POST":
            return b"Auth=example\n"
        return json.dumps(subs).encode()

    fetch = AsyncMock(side_effect=backend)
    monkeypatch.setattr(sources, "fetch", fetch)
    with pytest.raises(sources.Unavailable) as excinfo:
        await sources.articles(cfg["freshrss"], "", 5, feed="zzz")
    message = str(excinfo.value)
    assert "Feed 01, Feed 02" in message and "and 2 more" in message
    assert "Feed 11" not in message and "Feed 12" not in message


async def test_rss_paging_resumes_after_last_consumed_item(cfg, monkeypatch):
    items = [rss_item(i, f"match {i}" if i % 10 == 0 else f"item {i}") for i in range(250, 0, -1)]
    fetch = AsyncMock(side_effect=rss_backend(items))
    monkeypatch.setattr(sources, "fetch", fetch)
    titles, cont = [], ""
    for page in range(5):
        result = await sources.articles(cfg["freshrss"], "match", 5, continuation=cont)
        titles += [a["title"] for a in result["articles"]]
        stream = fetch.await_args_list[-1]
        if page == 0:
            assert "c" not in stream.kwargs["params"]
        else:
            assert stream.kwargs["params"]["c"] == cont
        cont = result["continuation"] or ""
        assert result["truncated"] is (cont != "")
        if cont:
            assert cont == result["articles"][-1]["title"].split()[-1]
    assert titles == [f"match {i}" for i in range(250, 0, -10)]
    assert [c.args[0] for c in fetch.await_args_list] == ["POST", "GET"] * 5


async def test_rss_scan_cap_keeps_continuation(cfg, monkeypatch):
    items = [rss_item(i) for i in range(1200, 0, -1)]
    fetch = AsyncMock(side_effect=rss_backend(items))
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await sources.articles(cfg["freshrss"], "zzz", 10)
    assert result == {"articles": [], "truncated": True, "continuation": "201"}
    streams = [c for c in fetch.await_args_list if "/stream/contents/" in c.args[1]]
    assert [s.kwargs["params"].get("c") for s in streams] == [None, "1001", "801", "601", "401"]
    result = await sources.articles(cfg["freshrss"], "zzz", 10, continuation="201")
    assert result == {"articles": [], "truncated": False, "continuation": None}


@pytest.mark.parametrize("bad", ["1a2b", "-5", "1 2", "+7", "٣"])
async def test_rss_continuation_validation(cfg, monkeypatch, bad):
    fetch = AsyncMock(side_effect=rss_backend([]))
    monkeypatch.setattr(sources, "fetch", fetch)
    with pytest.raises(sources.Unavailable, match="decimal"):
        await sources.articles(cfg["freshrss"], "", 5, continuation=bad)
    fetch.assert_not_awaited()


async def test_rss_tools_via_mcp(client, cfg, monkeypatch):
    fetch = AsyncMock(side_effect=rss_backend([rss_item(1, "Hello world", body="<p>Open source</p>")]))
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await tool_call(client, cfg, "freshrss", "freshrss_feeds")
    payload = json.loads(result["content"][0]["text"])
    assert [f["name"] for f in payload["folders"]] == ["News", "Food", "My Café", "Deep/Dives"]
    result = await tool_call(client, cfg, "freshrss", "freshrss_articles", topic="HELLO", feed="tech", limit=1)
    payload = json.loads(result["content"][0]["text"])
    assert payload["truncated"] is False and payload["continuation"] is None
    assert payload["articles"] == [{"title": "Hello world", "published": 1_700_000_000,
                                    "url": "https://example.org/1", "source": "Some Feed",
                                    "excerpt": "Open source", "read": False}]
    result = await tool_call(client, cfg, "freshrss", "freshrss_articles", continuation="x")
    assert "decimal" in json.loads(result["content"][0]["text"])["error"]


@pytest.mark.parametrize("query,operation", [("", "metadata"), (" red barn ", "smart")])
@pytest.mark.parametrize("paging", [{"nextCursor": "cursor"}, {"nextPage": "2"}, {"nextCursor": None, "nextPage": None}])
async def test_photo_scope(cfg, monkeypatch, query, operation, paging):
    item = {"id": "85151b8d-4ed7-44cd-a59b-d7d438d64aab", "exifInfo": {"latitude": 1, "city": "Linz"}}
    fetch = AsyncMock(return_value=json.dumps({"assets": {"items": [item], **paging}}))
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await sources.photos(cfg["immich"], date(2026, 1, 1), date(2026, 1, 2), "Linz", "Austria", 4, query)
    assert result["truncated"] == any(paging.values())
    assert result["photos"] == [{"id": item["id"], "url": "https://cloud.example/photos/" + item["id"],
                                 "taken": None, "city": "Linz", "country": None}]
    assert fetch.await_args.args == ("POST", f"http://immich-server:2283/api/search/{operation}")
    request = fetch.await_args.kwargs["json"]
    assert request["filter"] == {"type": {"eq": "IMAGE"}, "city": {"eq": "Linz"}, "country": {"eq": "Austria"},
                                 "takenAt": {"gte": "2026-01-01T00:00:00Z", "lt": "2026-01-03T00:00:00Z"}}
    assert request["withExif"] is True
    assert request.get("query", "") == query.strip()


async def tool_call(client, cfg, name, tool, **args):
    response = await client.post(f"/{name}/mcp", headers={"Authorization": "Bearer " + cfg[name]["bearer"],
                                                         "MCP-Protocol-Version": "2025-06-18"},
                                 json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                       "params": {"name": tool, "arguments": args}})
    assert response.status_code == 200
    return response.json()["result"]


def image_bytes(color, size, format, orientation=None):
    with Image.new("RGBA" if format == "PNG" else "RGB", size, color) as image, BytesIO() as data:
        exif = image.getexif()
        if orientation:
            exif[274] = orientation
        image.save(data, format=format, exif=exif)
        return data.getvalue()


def jpeg_block(block):
    assert block["type"] == "image" and block["mimeType"] == "image/jpeg"
    image = Image.open(BytesIO(base64.b64decode(block["data"], validate=True)))
    assert image.format == "JPEG" and not image.getexif()
    return image


async def test_view_pdf_pagination_and_image_via_mcp(client, cfg, monkeypatch):
    with pdfium.PdfDocument.new() as pdf, BytesIO() as data:
        for _ in range(5):
            pdf.new_page(200, 300).close()
        pdf.save(data)
        pdf_bytes = data.getvalue()
    png = image_bytes((255, 0, 0, 0), (1800, 600), "PNG")

    async def backend(request):
        if request.url.path.endswith("/preview/"):
            assert request.headers["Authorization"] == "Token example"
            body = png if "/28/" in request.url.path else pdf_bytes
        else:
            body = pdf_bytes if request.url.path.endswith(".pdf") else png
        return httpx.Response(200, content=body)

    backend_transport(monkeypatch, backend)
    for name, args in [("nextcloud", {"path": "five.pdf"}), ("paperless", {"document_id": 27})]:
        result = await tool_call(client, cfg, name, name + "_view", pages=4, **args)
        assert "structuredContent" not in result
        meta, *images = result["content"]
        assert meta["type"] == "text"
        assert json.loads(meta["text"]) == {**args, "page": 1, "pages": 4, "page_count": 5, "next_page": 5}
        assert len(images) == 4
        with jpeg_block(images[0]) as image:
            assert image.height == 1600
        end = await tool_call(client, cfg, name, name + "_view", page=5, pages=4, **args)
        assert json.loads(end["content"][0]["text"])["next_page"] is None
        assert len(end["content"]) == 2
        invalid = await tool_call(client, cfg, name, name + "_view", pages=5, **args)
        assert invalid["isError"]
        invalid = await tool_call(client, cfg, name, name + "_view", page=6, **args)
        assert "past the end" in invalid["content"][0]["text"]
    for name, args in [("nextcloud", {"path": "image.png"}), ("paperless", {"document_id": 28})]:
        result = await tool_call(client, cfg, name, name + "_view", **args)
        meta, image_block = result["content"]
        assert json.loads(meta["text"])["page_count"] == 1
        with jpeg_block(image_block) as image:
            assert image.width == 1600 and image.getpixel((0, 0)) == (255, 255, 255)


async def test_immich_view_via_mcp(client, cfg, monkeypatch):
    ids = ["85151b8d-4ed7-44cd-a59b-d7d438d64aab", "85151b8d-4ed7-44cd-a59b-d7d438d64aac"]
    sample = image_bytes("red", (1600, 800), "JPEG", orientation=6)
    requests = []
    deny = False

    async def backend(request):
        assert request.url.params == httpx.QueryParams(size="preview")
        assert request.headers["x-api-key"] == "example" and request.method == "GET"
        requests.append(request.url.path)
        return httpx.Response(403, content=b"private error") if deny else httpx.Response(200, content=sample)

    backend_transport(monkeypatch, backend)
    for invalid in [[], ["not a uuid"], [ids[0]] * 7]:
        result = await tool_call(client, cfg, "immich", "immich_view", photo_ids=invalid)
        assert result["isError"]
    assert not requests
    result = await tool_call(client, cfg, "immich", "immich_view", photo_ids=ids)
    assert "structuredContent" not in result
    assert requests == [f"/api/assets/{i}/thumbnail" for i in ids]
    meta, *images = result["content"]
    assert json.loads(meta["text"]) == {"photo_ids": ids}
    assert len(images) == 2
    with jpeg_block(images[0]) as image:
        assert image.size == (512, 1024)
    deny = True
    result = await tool_call(client, cfg, "immich", "immich_view", photo_ids=ids)
    block, = result["content"]
    assert json.loads(block["text"]) == {"error": sources.IMMICH_VIEW_DENIED}
    assert "asset.view" in block["text"] and "private error" not in block["text"]


def test_render_guards(tmp_path, monkeypatch):
    path = tmp_path / "input"
    with pdfium.PdfDocument.new() as pdf:
        pdf.new_page(20_000, 20_000).close()
        pdf.save(path)
        with pytest.raises(sources.Unavailable, match="PDF page dimensions"):
            sources.render_pages(path, 1, 1, True)
    path.write_bytes(b"%PDF-1.6")
    with pytest.raises(sources.Unavailable, match="damaged or password-protected"):
        sources.render_pages(path, 1, 1, True)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 500)
    path.write_bytes(image_bytes("blue", (40, 40), "PNG"))
    with pytest.raises(sources.Unavailable, match="decoding limit"):
        sources.render_image(path, 1600)


def test_image_limits_before_decoding(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "JPEG_PIXELS", 2000)
    monkeypatch.setattr(sources, "OTHER_IMAGE_PIXELS", 500)
    path = tmp_path / "input"
    for format, blocked in [("PNG", (Image.Image, "thumbnail")), ("WEBP", (Image, "open"))]:
        path.write_bytes(image_bytes("blue", (40, 40), format))
        with monkeypatch.context() as m:
            m.setattr(*blocked, lambda *args, **kwargs: pytest.fail("oversize image reached decoder"))
            with pytest.raises(sources.Unavailable, match="decoding limit"):
                sources.render_image(path, 1600)
    for format in ("JPEG", "MPO"):
        with Image.new("RGB", (40, 40)) as im:
            options = {"save_all": True, "append_images": [im]} if format == "MPO" else {}
            im.save(path, format=format, **options)
        with Image.open(path) as image:
            assert image.format == format
        assert sources.render_image(path, 1600)
        monkeypatch.setattr(sources, "JPEG_PIXELS", 1500)
        with pytest.raises(sources.Unavailable, match="decoding limit"):
            sources.render_image(path, 1600)
        monkeypatch.setattr(sources, "JPEG_PIXELS", 2000)


def stopped_render(path, *_):
    marker, mode = Path(path).read_text().splitlines()
    Path(marker).write_text(str(os.getpid()))
    if mode == "crash":
        os._exit(1)
    time.sleep(60)


@pytest.mark.parametrize("mode,error", [("slow", "Preview rendering timed out"),
                                        ("crash", "preview renderer stopped unexpectedly")])
async def test_render_worker_stops_and_frees_gate(client, cfg, monkeypatch, tmp_path, mode, error):
    marker = tmp_path / "worker.pid"
    sample = image_bytes("blue", (40, 40), "PNG")

    async def backend(request):
        body = f"{marker}\n{mode}".encode() if request.url.path.endswith("stop.png") else sample
        return httpx.Response(200, content=body)

    backend_transport(monkeypatch, backend)
    result = await tool_call(client, cfg, "nextcloud", "nextcloud_view", path="good.png")
    assert len(result["content"]) == 2
    with monkeypatch.context() as m:
        m.setattr(sources, "render_pages", stopped_render)
        m.setattr(sources, "RENDER_TIMEOUT", 2)
        result = await asyncio.wait_for(
            tool_call(client, cfg, "nextcloud", "nextcloud_view", path="stop.png"), timeout=5,
        )
    assert error in json.loads(result["content"][0]["text"])["error"]
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)
    result = await asyncio.wait_for(
        tool_call(client, cfg, "nextcloud", "nextcloud_view", path="good.png"), timeout=5,
    )
    assert len(result["content"]) == 2


async def test_heavy_calls_share_gate(client, cfg, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()

    async def read(*args):
        entered.set()
        await release.wait()
        return {"text": "done"}

    view = AsyncMock(return_value=({}, []))
    monkeypatch.setattr(sources, "file_text", read)
    monkeypatch.setattr(sources, "paperless_view", view)
    reading = asyncio.create_task(tool_call(client, cfg, "nextcloud", "nextcloud_read", path="doc.pdf"))
    await entered.wait()
    viewing = asyncio.create_task(tool_call(client, cfg, "paperless", "paperless_view", document_id=5))
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(viewing), timeout=0.05)
        view.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(reading, viewing)
    view.assert_awaited_once()


def test_video_ids():
    assert sources.video_id("https://youtu.be/jNQXAC9IVRw?t=2") == "jNQXAC9IVRw"
    assert sources.video_id("https://www.youtube.com/watch?v=jNQXAC9IVRw") == "jNQXAC9IVRw"
    for value in ["https://example.org/watch?v=jNQXAC9IVRw", "file:///etc/hosts", "http://localhost/"]:
        with pytest.raises(sources.Unavailable):
            sources.video_id(value)


def test_registration_preserves_existing_and_is_idempotent(cfg, monkeypatch):
    existing = {"url": "http://other/mcp", "info": {"id": "other"}, "type": "mcp",
                "config": {"enable": True}, "key": "other"}
    state = {"TOOL_SERVER_CONNECTIONS": [existing]}
    writes = []

    class LocalAPI:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 3001)

        def request(self, method, url, data, headers):
            assert headers["Authorization"] == "Bearer local"
            if url == "/api/v1/users/?role=admin":
                self.body = {"total": 1, "users": [{"id": "owner", "role": "admin"}]}
            elif url == "/api/v1/configs/connectors/verify":
                name = json.loads(data)["info"]["id"].removeprefix("library_")
                self.body = {"status": True, "specs": [{}] * setup.SERVICES[name][2]}
            else:
                assert url == "/api/v1/configs/connectors"
                if method == "POST":
                    writes.append(data)
                    state.update(json.loads(data))
                self.body = state

        def getresponse(self):
            import io
            result = io.BytesIO(json.dumps(self.body).encode())
            result.status = 200
            return result

        def close(self):
            pass

    monkeypatch.setattr(setup, "local_secret", lambda *args: "local")
    monkeypatch.setattr(setup.http.client, "HTTPConnection", LocalAPI)
    setup.register(cfg)
    setup.register(cfg)
    assert len(writes) == 1
    connections = state["TOOL_SERVER_CONNECTIONS"]
    assert len(connections) == 6 and connections[0] == existing
    assert all(c["config"]["access_grants"][0]["principal_id"] == "owner" for c in connections[1:])
    connections[-1]["config"]["access_grants"] = []
    with pytest.raises(SystemExit, match="conflict"):
        setup.register(cfg)
    assert len(writes) == 1


def test_secret_candidates(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(setup, "SECRETS", tmp_path)
    env = tmp_path / "paperless.env"
    env.write_text("PAPERLESS_ADMIN_PASSWORD=wrong\nPAPERLESS_DBPASS=wrong\nPAPERLESS_API_TOKEN='sample'\n")
    (tmp_path / "webui.env").write_text("WEBUI_SECRET_KEY=wrong\n")
    (tmp_path / "immich.key").write_text("example\n")
    assert list(setup.existing("paperless")) == [(env, "PAPERLESS_API_TOKEN")]
    assert list(setup.existing("webui")) == []
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert setup.local_secret("paperless", "token") == "sample"
    assert setup.local_secret("immich", "key") == "example"
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    monkeypatch.setattr(setup.getpass, "getpass", lambda prompt: "manual")
    assert setup.local_secret("immich", "key") == "manual"
    assert not capsys.readouterr().out


def test_temporary_login_revoked_on_failure(monkeypatch):
    import io
    requests = []

    class LoginAPI:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 3001)

        def request(self, method, url, data, headers):
            requests.append((method, url, headers.get("Authorization")))

        def getresponse(self):
            response = io.BytesIO(b'{"token":"temporary","role":"admin"}')
            response.status = 200
            return response

        def close(self):
            pass

    monkeypatch.setattr(setup, "ask", lambda label: "admin@example.invalid")
    monkeypatch.setattr(setup.getpass, "getpass", lambda prompt: "sample")
    monkeypatch.setattr(setup.http.client, "HTTPConnection", LoginAPI)

    def fail(config, api):
        raise SystemExit("test failure")
    monkeypatch.setattr(setup, "register_connections", fail)
    with pytest.raises(SystemExit, match="test failure"):
        setup.register({}, login=True)
    assert requests == [("POST", "/api/v1/auths/signin", None),
                        ("POST", "/api/v1/auths/signout", "Bearer temporary")]


def caption_data(manual=(), generated=(), audio=None, default=None):
    tracks = [{"languageCode": code, "name": {"runs": [{"text": code}]}, "baseUrl": "https://www.youtube.com/x",
               **({"kind": "asr"} if asr else {})}
              for codes, asr in ((manual, False), (generated, True)) for code in codes]
    data = {"captionTracks": tracks}
    if audio is not None:
        data["audioTracks"] = audio
    if default is not None:
        data["defaultAudioTrackIndex"] = default
    return data


DUBS = [{"audioTrackId": "ar.10"}, {"audioTrackId": "de-DE.4"}, {"audioTrackId": "en.10"}]


@pytest.mark.parametrize("data,language,expected", [
    # Dubbed video: ".4" marks the original, whatever YouTube lists first or selects by default.
    (caption_data(generated=("ar", "de", "en"), audio=DUBS, default=0), "", ("de", True)),
    (caption_data(generated=("ar", "de", "en"), audio=DUBS), "en", ("en", True)),
    # Many translations: the single generated track shows what is spoken.
    (caption_data(manual=("af", "ar", "en"), generated=("en",), audio=[{}]), "", ("en", False)),
    (caption_data(manual=("fr", "de-DE"), generated=("de",)), "", ("de-DE", False)),
    (caption_data(manual=("fr", "de-DE")), "de", ("de-DE", False)),
    # No generated track: YouTube's default caption track.
    (caption_data(manual=("af", "ja"), audio=[{"defaultCaptionTrackIndex": 1}]), "", ("ja", False)),
    # Nothing marks an original: English, then German, then whatever exists.
    (caption_data(manual=("af", "de", "en")), "", ("en", False)),
    (caption_data(manual=("af", "ja")), "", ("af", False)),
    (caption_data(manual=("en",)), "fr", None),
])
def test_caption_language(monkeypatch, data, language, expected):
    from types import SimpleNamespace

    from youtube_transcript_api import _transcripts

    monkeypatch.setattr(_transcripts.TranscriptListFetcher, "_fetch_captions_json", lambda *args: data)
    monkeypatch.setattr(_transcripts.Transcript, "fetch", lambda self: [
        SimpleNamespace(start=0, text=f"{self.language_code} {self.is_generated}")])
    if expected is None:
        with pytest.raises(sources.Unavailable, match="that video or language"):
            sources.captions("jNQXAC9IVRw", language, 0)
    else:
        result = sources.captions("jNQXAC9IVRw", language, 0)
        assert result["language"] == expected[0]
        assert result["text"] == f"[0s] {expected[0]} {expected[1]}"
