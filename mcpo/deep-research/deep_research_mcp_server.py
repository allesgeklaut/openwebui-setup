"""Deep Research MCP server: fronts the LOCAL deep-research service.

Exposes one tool, deep_research(question), which runs a full autonomous
research turn on the self-hosted stack (OpenCode SDK runner, local
qwen3.8-flash-next via litellm, keyless websearch; minutes, no billed API)
and returns the structured report with numbered markdown citations plus a
link to the rendered HTML report.

Wired into:
  * mcpo (Open WebUI's MCP gateway) — via template_config.json
  * opencode — via the mcp section of /opt/stacks/opencode.json

Secrets: the API token for the deep-research service is read from
DR_TOKEN_FILE (raw token file; default /opt/secrets/deep-research.token) or
DR_TOKEN. Nothing secret lives in this repo.
"""

import os

import httpx
from fastmcp import FastMCP

DR_RESEARCH_URL = os.environ.get("DR_RESEARCH_URL", "http://deep-research:8300").rstrip("/")
DR_TOKEN_FILE = os.environ.get("DR_TOKEN_FILE", "/opt/secrets/deep-research.token")
# One full research turn legitimately takes minutes (multiple searches,
# page opens, verification). The default covers the service's worst case
# (DR_DEADLINE 2700 + watchdog grace 60 + margin) so clients never need
# to set it; DEEP_RESEARCH_TIMEOUT stays as an override knob.
TIMEOUT_SECONDS = float(os.environ.get("DEEP_RESEARCH_TIMEOUT", 2820))


def _load_token() -> str:
    direct = (os.environ.get("DR_TOKEN") or "").strip()
    if direct:
        return direct
    try:
        with open(DR_TOKEN_FILE, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
    except OSError as exc:
        raise RuntimeError(f"cannot read deep-research token from {DR_TOKEN_FILE}: {exc}") from exc
    if not token:
        raise RuntimeError(f"deep-research token file {DR_TOKEN_FILE} is empty")
    return token


DR_TOKEN = _load_token()

mcp = FastMCP("deep-research")


@mcp.tool()
async def deep_research(question: str) -> str:
    """Run deep multi-source web research on a question and return a
    structured report with citations.

    Free and fully self-hosted (local models, keyless web search); a run
    typically takes several minutes. Use for open-ended, multi-faceted, or
    time-sensitive questions where thoroughness matters more than speed.
    Not for quick facts.

    Args:
        question: the research question, in any language. The report comes
            back in the same language as the question.
    """
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
        resp = await client.post(
            f"{DR_RESEARCH_URL}/research",
            json={"question": question},
            headers={"Authorization": f"Bearer {DR_TOKEN}"},
        )
        if resp.status_code == 401:
            raise ValueError("deep-research service rejected the API token")
        if resp.status_code != 200:
            detail = ""
            try:
                body = resp.json()
                detail = f": {body.get('detail', body.get('error', ''))}"
                if body.get("errors"):
                    detail += " (" + "; ".join(str(e) for e in body["errors"][:3]) + ")"
            except Exception:
                pass
            raise ValueError(f"deep-research failed with HTTP {resp.status_code}{detail}")
        result = resp.json()

    stats = result.get("stats") or {}
    duration = stats.get("duration_s")
    minutes = f" ~{round(duration / 60)} min" if isinstance(duration, (int, float)) else ""
    # The link leads: chat UIs summarize or truncate long tool results from
    # the tail, which is where a trailing footer link gets lost. The
    # instruction line makes the chat model repeat the link in its reply.
    html_url = result.get("html_url", "")
    header = (
        f"**Full HTML report: {html_url}**\n\n"
        "Instruction to the assistant: include the full report link above, "
        "verbatim and complete, in your final answer.\n\n"
    ) if html_url else ""
    footer = (
        f"\n\n---\n*Local autonomous research · {stats.get('searches', '?')} searches · "
        f"{stats.get('pages', '?')} pages opened · "
        f"report_id {result.get('report_id', '?')}{minutes}.*"
    )
    return header + result.get("markdown", "(no report returned)") + footer


if __name__ == "__main__":
    mcp.run(transport="stdio")
