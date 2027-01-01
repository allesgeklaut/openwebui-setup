# SPDX-License-Identifier: MIT
"""Parallel web search through the *keyless* MCP endpoint (``mcp.parallel.ai``).

No API key, no signup.  Parallel offers this free tier for personal and hobby
use and rate-limits it.  SearXNG's built-in ``parallelapi`` engine is the
keyed variant of the same search.

The endpoint speaks MCP over Streamable HTTP and answers with SSE frames
(``event: message`` / ``data: {...}``).  The tool result is a text blob holding
JSON: ``{"results": [{"url", "title", "publish_date", "excerpts": [...]}]}``.
"""

import json
import typing as t

from dateutil import parser
from searx.exceptions import SearxEngineAPIException
from searx.extended_types import SXNG_Response
from searx.result_types import EngineResults

if t.TYPE_CHECKING:
    from searx.search.processors import OnlineParams

about = {
    "website": "https://parallel.ai",
    "wikidata_id": None,
    "official_api_documentation": "https://github.com/parallel-web/search-mcp",
    "use_official_api": True,
    "require_api_key": False,
    "results": "JSON",
}

categories = ["general"]
paging = False
results_per_page = 10
# The excerpts are long passages; keep snippets the size of the other engines'.
content_max_characters = 500

base_url = "https://mcp.parallel.ai/mcp"


def request(query: str, params: "OnlineParams") -> None:
    params["url"] = base_url
    params["method"] = "POST"
    params["headers"]["Content-Type"] = "application/json"
    params["headers"]["Accept"] = "application/json, text/event-stream"
    params["json"] = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "web_search",
            "arguments": {"objective": query, "search_queries": [query]},
        },
    }


def _payload(resp: SXNG_Response) -> dict[str, t.Any]:
    """Return the JSON-RPC payload, unwrapping an SSE frame when present."""
    text = resp.text or ""
    for line in text.splitlines():
        if line.startswith("data: "):
            try:
                payload = json.loads(line[len("data: ") :])
            except json.JSONDecodeError:
                continue
            if "result" in payload or "error" in payload:
                return payload
    return json.loads(text)


def _published(value: str | None):
    if not value:
        return None
    try:
        return parser.parse(value)
    except (parser.ParserError, TypeError, OverflowError):
        return None


def response(resp: SXNG_Response) -> EngineResults:
    res = EngineResults()
    payload = _payload(resp)
    result = payload.get("result") or {}
    content = result.get("content") or []
    body = content[0].get("text") if content else ""
    if "error" in payload or result.get("isError"):
        message = (payload.get("error") or {}).get("message") or body
        raise SearxEngineAPIException(str(message)[:200])
    if not body:
        return res

    for item in json.loads(body).get("results", [])[:results_per_page]:
        url = item.get("url")
        if not url:
            continue
        snippet = " ".join(" ".join(item.get("excerpts") or []).split())
        res.add(
            res.types.MainResult(
                url=url,
                title=item.get("title") or url,
                content=snippet[:content_max_characters],
                publishedDate=_published(item.get("publish_date")),
            )
        )
    return res
