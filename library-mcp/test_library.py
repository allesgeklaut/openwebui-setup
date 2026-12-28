import json
from datetime import date
from unittest.mock import AsyncMock

import httpx
import pytest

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
    fetch = AsyncMock(side_effect=[dav, dav, b"PDF data", b"a" * 12001])
    monkeypatch.setattr(sources, "fetch", fetch)
    nc = cfg["nextcloud"]
    for query in ("", "A&B"):
        listing = await sources.files(nc, "In", query, 10)
        assert [x["path"] for x in listing["entries"]] == ["In/A&B.pdf"]
    assert b"<d:href>/files/reader/In</d:href>" in fetch.await_args.kwargs["content"]
    assert b"A&amp;B" in fetch.await_args.kwargs["content"]
    assert (await sources.file_text(nc, "In/A&B.pdf", 12000))["text"] == "a"
    assert [c.args[0] for c in fetch.await_args_list] == ["PROPFIND", "SEARCH", "GET", "PUT"]
    assert fetch.await_args.args[1] == "http://tika:9998/tika"
    assert "auth" not in fetch.await_args.kwargs


async def test_documents(cfg, monkeypatch):
    doc = {"id": 27, "title": "Bill", "created": "2026-01-02", "content": "private text"}
    fetch = AsyncMock(side_effect=[json.dumps({"results": [doc]}), json.dumps(doc)])
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await sources.documents(cfg["paperless"], "bill", 1)
    assert "content" not in result["documents"][0]
    assert (await sources.document(cfg["paperless"], 27, 0))["text"] == "private text"
    assert all(c.args[0] == "GET" for c in fetch.await_args_list)


async def test_rss(cfg, monkeypatch):
    feed = {"items": [{"title": "New", "summary": {"content": "<p>Open source</p>"}},
                      {"title": "Old", "categories": ["user/-/state/com.google/read"]}]}
    fetch = AsyncMock(side_effect=[b"Auth=example\n", json.dumps(feed)])
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await sources.unread(cfg["freshrss"], "", 5)
    assert len(result["articles"]) == 1
    assert result["articles"][0]["excerpt"] == "Open source"
    assert fetch.await_args.args[0] == "GET"
    assert fetch.await_args.kwargs["params"]["xt"].endswith("/read")


async def test_photo_scope(cfg, monkeypatch):
    item = {"id": "85151b8d-4ed7-44cd-a59b-d7d438d64aab", "exifInfo": {"latitude": 1, "city": "Linz"}}
    fetch = AsyncMock(return_value=json.dumps({"assets": {"items": [item]}}))
    monkeypatch.setattr(sources, "fetch", fetch)
    result = await sources.photos(cfg["immich"], date(2026, 1, 1), date(2026, 1, 2), "Linz", "", 4)
    assert "latitude" not in str(result) and "/photos/" in str(result)
    assert fetch.await_args.args[1].endswith("/api/search/metadata")
    filters = fetch.await_args.kwargs["json"]["filter"]
    assert filters["takenAt"]["lt"] == "2026-01-03T00:00:00Z"
    assert filters["city"] == {"eq": "Linz"}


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
