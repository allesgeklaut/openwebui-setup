"""In-container MCP smoke tests: report status without printing user content."""
import argparse
import asyncio
import json
from pathlib import PurePosixPath

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from server import CONFIG
from sources import IMAGE_TYPES, IMMICH_VIEW_DENIED


async def check(name, key, nextcloud_path):
    probes = {
        "nextcloud": [("nextcloud_files", {"limit": 20})],
        "paperless": [("paperless_search", {"created_from": "0001-01-01", "limit": 1})],
        "freshrss": [("freshrss_feeds", {}), ("freshrss_articles", {"limit": 1})],
        "youtube": [("youtube_transcript", {"video": "jNQXAC9IVRw"})],
        "immich": [("immich_photos", {"limit": 1})],
    }
    url = f"http://127.0.0.1:8000/{name}/mcp"
    async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + key}, trust_env=False,
                                 timeout=httpx2.Timeout(190, connect=5)) as http:
        async with streamable_http_client(url, http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                if not tools or not all(t.annotations and t.annotations.read_only_hint for t in tools):
                    return "unexpected tools"
                payload = {}
                for tool, args in probes[name]:
                    result = await session.call_tool(tool, args)
                    if result.is_error:
                        return "tool failed"
                    payload = json.loads(result.content[0].text)
                    if "error" in payload:
                        return payload["error"]
                if name == "youtube":
                    return "OK" if payload.get("text") else "no captions returned"
                if name == "nextcloud":
                    path = nextcloud_path or next(
                        (entry["path"] for entry in payload["entries"] if not entry["folder"]
                         and PurePosixPath(entry["path"]).suffix.lower() in IMAGE_TYPES | {".pdf"}), None,
                    )
                    if not path:
                        return "lookup OK; view skipped (pass --nextcloud-path with an image or PDF)"
                    return await check_view(session, "nextcloud_view", {"path": path})
                if name == "paperless":
                    if not payload["documents"]:
                        return "lookup OK; view skipped (no documents)"
                    return await check_view(
                        session, "paperless_view", {"document_id": payload["documents"][0]["id"]},
                    )
                if name == "immich":
                    if not payload["photos"]:
                        return "lookup OK; view skipped (no photos)"
                    return await check_view(session, "immich_view", {"photo_ids": [payload["photos"][0]["id"]]})
                return "OK"


async def check_view(session, tool, args):
    result = await session.call_tool(tool, args)
    if result.is_error or result.structured_content is not None or not result.content:
        return "unexpected view result"
    metadata, *images = result.content
    if metadata.type != "text":
        return "unexpected view metadata"
    payload = json.loads(metadata.text)
    if payload.get("error") == IMMICH_VIEW_DENIED:
        return IMMICH_VIEW_DENIED
    if "error" in payload:
        return "view failed"
    if len(images) != 1 or images[0].type != "image" or images[0].mime_type != "image/jpeg":
        return "missing JPEG preview"
    return "OK"


async def main(nextcloud_path):
    failed = False
    for name, cfg in json.loads(CONFIG.read_text()).items():
        try:
            status = await check(name, cfg["bearer"], nextcloud_path)
        except Exception as exc:
            status = type(exc).__name__
        print(f"{name}: {status}")
        failed |= status != "OK"
    return int(failed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nextcloud-path", help="Path to a test image or PDF relative to Nextcloud Files")
    raise SystemExit(asyncio.run(main(parser.parse_args().nextcloud_path)))
