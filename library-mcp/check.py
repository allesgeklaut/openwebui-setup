"""In-container MCP smoke tests: report status without printing user content."""
import asyncio
import json

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from server import CONFIG


async def check(name, key):
    probes = {
        "nextcloud": ("nextcloud_files", {"limit": 1}),
        "paperless": ("paperless_search", {"query": "invoice", "limit": 1}),
        "freshrss": ("freshrss_unread", {"limit": 1}),
        "youtube": ("youtube_transcript", {"video": "jNQXAC9IVRw"}),
        "immich": ("immich_photos", {"limit": 1}),
    }
    url = f"http://127.0.0.1:8000/{name}/mcp"
    tool, args = probes[name]
    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + key}, trust_env=False) as http:
        async with streamable_http_client(url, http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                if not tools or not all(t.annotations and t.annotations.readOnlyHint for t in tools):
                    return "unexpected tools"
                result = await session.call_tool(tool, args)
                if result.isError:
                    return "tool failed"
                payload = json.loads(result.content[0].text)
                if name == "youtube" and not payload.get("text"):
                    return "no captions returned"
                return payload.get("error", "OK")


async def main():
    failed = False
    for name, cfg in json.loads(CONFIG.read_text()).items():
        try:
            status = await check(name, cfg["bearer"])
        except Exception as exc:
            status = type(exc).__name__
        print(f"{name}: {status}")
        failed |= status != "OK"
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
