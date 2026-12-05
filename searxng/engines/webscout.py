# SPDX-License-Identifier: MIT
"""Web search via the local ``research-search`` service (local "web scout").

The stack's own agent-backed search: :ref:`research-search/app.py` serves
``POST /search {"query", "count"}`` → ``[{"link", "title", "snippet"}]``,
running one web-scout runner invocation per search — a bun + OpenCode SDK
process that performs one keyless websearch through the local bolt slot
(MiMo-9B via litellm) and prints the harvested results; the agent
never synthesizes anything. Adding it here makes SearXNG the single
consolidated entry point over every search backend: the keyed Exa API,
the keyless APIs, and the local agent.

Differences from the other engines worth knowing:

- **Cost**: unbilled — the runner uses the keyless built-in websearch and
  the local model (GPU time only), unlike the keyed API engines.
- **Latency**: an agent round-trip takes ~4-10 s warm; a cold request pays
  the on-demand bolt container boot (~8-12 s) but still answers — still
  the slowest engine on the instance, so it stays opt-in.
- **Privacy**: searches go to the keyless providers from this host's IP,
  the same as SearXNG's other engines; the optional ``SCOUT_PROXY`` on the
  research-search side routes the runner's egress through a proxy.

The bearer token is injected at container startup by ``entrypoint-wrapper.sh``
(the ``__SCOUT_TOKEN__`` placeholder pattern, same as ``__EXA_API_KEY__``);
the token itself lives only in ``/opt/secrets/research-search.token``.
"""

import typing as t

from searx.extended_types import SXNG_Response
from searx.result_types import EngineResults

if t.TYPE_CHECKING:
    from searx.search.processors import OnlineParams

about = {
    "website": "https://opencode.ai",
    "wikidata_id": None,
    "official_api_documentation": None,
    "use_official_api": True,
    "require_api_key": True,
    "results": "JSON",
}

categories = ["general"]
paging = False
results_per_page = 10

# SearXNG's default network is https-only (network.initialize pins curl to
# PROTOCOLS_STR=https unless a network/engine opts out), so talking to the
# plain-http internal research-search service requires opting in here.
enable_http = True

# Internal service (same compose network), not reachable from outside.
base_url = "http://research-search:8080/search"

api_key: str | None = None
"""Bearer token for research-search, injected via the __SCOUT_TOKEN__ placeholder."""


def request(query: str, params: "OnlineParams") -> None:
    params["url"] = base_url
    params["method"] = "POST"
    params["headers"]["Content-Type"] = "application/json"
    params["headers"]["Authorization"] = f"Bearer {api_key}"
    params["json"] = {"query": query, "count": results_per_page}


def response(resp: SXNG_Response) -> EngineResults:
    res = EngineResults()
    for item in resp.json() or []:
        if not isinstance(item, dict):
            continue
        url = item.get("link")
        if not url:
            continue
        res.add(
            res.types.MainResult(
                url=url,
                title=(item.get("title") or url).strip(),
                content=item.get("snippet") or "",
            )
        )
    return res
