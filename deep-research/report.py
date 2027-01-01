"""Report contract for the deep-research service.

Three concerns live here, all stdlib-only:

  * validate_report()  -- fail-closed schema + citation-integrity check for
    the agent's report.json.  Returns human-readable errors so the repair
    driver can feed them straight back to the agent.
  * md_html()          -- markdown-subset renderer (escape FIRST, then
    convert), so agent-authored prose can never smuggle raw HTML into the
    served page.
  * render_report()/render_index()/build_markdown() -- the deterministic
    "bold futuristic" HTML templates.  The agent never writes HTML; every
    byte of presentation is owned by these templates, with the vendored
    Chart.js inlined so reports render fully offline.
"""

from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_DIR = BASE_DIR / "templates"
VENDOR_CHART_JS = BASE_DIR / "vendor" / "chart.umd.js"
FONT_DIR = BASE_DIR / "vendor" / "fonts"

CHART_TYPES = ("line", "bar", "doughnut", "radar", "area", "stacked-area", "mixed-bar-line")

TOP_KEYS = ("schema_version", "question", "date", "summary", "sections",
            "key_findings", "sources", "assets", "charts", "stats")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CITATION_RE = re.compile(r"\[(\d{1,3})\]")

# ---------------------------------------------------------------- validation


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)) or _is_int(value)


def _check_str(errs: list[str], obj, key: str, where: str, *,
               min_len: int = 1, max_len: int) -> None:
    value = obj.get(key)
    if not isinstance(value, str):
        errs.append(f"{where}: '{key}' must be a string")
    elif len(value) < min_len:
        errs.append(f"{where}: '{key}' must not be empty")
    elif len(value) > max_len:
        errs.append(f"{where}: '{key}' exceeds {max_len} characters")


def _http_url(value) -> bool:
    return isinstance(value, str) and re.match(r"^https?://[^\s]+$", value) is not None


def validate_report(data) -> list[str]:
    """Validate the report.json contract; [] means valid.

    Every rule is phrased as a concrete, repairable error message.
    """
    errs: list[str] = []
    if not isinstance(data, dict):
        return ["report.json: top level must be a JSON object"]

    extra = sorted(set(data) - set(TOP_KEYS))
    if extra:
        errs.append(f"report.json: unexpected top-level key(s): {', '.join(extra)}")
    missing = sorted(set(TOP_KEYS) - set(data))
    if missing:
        errs.append(f"report.json: missing top-level key(s): {', '.join(missing)}")
    if errs:
        return errs

    if data["schema_version"] != 1:
        errs.append(f"report.json: schema_version must be 1 (got {data['schema_version']!r})")
    _check_str(errs, data, "question", "report.json", max_len=2000)
    if not isinstance(data["date"], str) or not _DATE_RE.match(data["date"]):
        errs.append("report.json: 'date' must be YYYY-MM-DD")
    _check_str(errs, data, "summary", "report.json", max_len=2000)

    # sections -----------------------------------------------------------
    sections = data["sections"]
    if not isinstance(sections, list) or not 1 <= len(sections) <= 12:
        errs.append("report.json: 'sections' must be a list of 1-12 items")
        sections = []
    for idx, sec in enumerate(sections, 1):
        where = f"sections[{idx}]"
        if not isinstance(sec, dict):
            errs.append(f"{where}: must be an object")
            continue
        extra = sorted(set(sec) - {"title", "body", "citations"})
        if extra:
            errs.append(f"{where}: unexpected key(s): {', '.join(extra)}")
        for req in ("title", "body", "citations"):
            if req not in sec:
                errs.append(f"{where}: missing '{req}'")
        if "title" in sec:
            _check_str(errs, sec, "title", where, max_len=200)
        if "body" in sec:
            _check_str(errs, sec, "body", where, max_len=20000)
        cites = sec.get("citations")
        if not isinstance(cites, list) or not cites:
            errs.append(f"{where}: 'citations' must be a non-empty list of source numbers")
        elif not all(_is_int(n) and 1 <= n <= 999 for n in cites):
            errs.append(f"{where}: 'citations' entries must be integers 1-999")

    # key findings ---------------------------------------------------------
    findings = data["key_findings"]
    if not isinstance(findings, list) or not 1 <= len(findings) <= 15:
        errs.append("report.json: 'key_findings' must be a list of 1-15 strings")
        findings = []
    for idx, item in enumerate(findings, 1):
        if not isinstance(item, str) or not 1 <= len(item) <= 500:
            errs.append(f"key_findings[{idx}]: must be a string of 1-500 characters")

    # sources --------------------------------------------------------------
    sources = data["sources"]
    if not isinstance(sources, list) or not 1 <= len(sources) <= 40:
        errs.append("report.json: 'sources' must be a list of 1-40 items")
        sources = []
    ns: list[int] = []
    for idx, src in enumerate(sources, 1):
        where = f"sources[{idx}]"
        if not isinstance(src, dict):
            errs.append(f"{where}: must be an object")
            continue
        extra = sorted(set(src) - {"n", "title", "url"})
        if extra:
            errs.append(f"{where}: unexpected key(s): {', '.join(extra)}")
        for req in ("n", "title", "url"):
            if req not in src:
                errs.append(f"{where}: missing '{req}'")
        if "n" in src and not _is_int(src["n"]):
            errs.append(f"{where}: 'n' must be an integer")
        elif "n" in src:
            ns.append(src["n"])
        if "title" in src:
            _check_str(errs, src, "title", where, max_len=300)
        if "url" in src and not _http_url(src["url"]):
            errs.append(f"{where}: 'url' must be an http(s) URL")
    if sources and sorted(ns) != list(range(1, len(sources) + 1)):
        errs.append("report.json: source 'n' values must be exactly 1..N without gaps or duplicates")

    # assets ---------------------------------------------------------------
    assets = data["assets"]
    if not isinstance(assets, list) or len(assets) > 6:
        errs.append("report.json: 'assets' must be a list of at most 6 items")
        assets = []
    for idx, asset in enumerate(assets, 1):
        where = f"assets[{idx}]"
        if not isinstance(asset, dict):
            errs.append(f"{where}: must be an object")
            continue
        extra = sorted(set(asset) - {"url", "caption"})
        if extra:
            errs.append(f"{where}: unexpected key(s): {', '.join(extra)}")
        for req in ("url", "caption"):
            if req not in asset:
                errs.append(f"{where}: missing '{req}'")
        if "url" in asset and not _http_url(asset["url"]):
            errs.append(f"{where}: 'url' must be an http(s) URL")
        if "caption" in asset:
            _check_str(errs, asset, "caption", where, max_len=300)

    # charts ---------------------------------------------------------------
    charts = data["charts"]
    if not isinstance(charts, list) or len(charts) > 10:
        errs.append("report.json: 'charts' must be a list of at most 10 items")
        charts = []
    for idx, chart in enumerate(charts, 1):
        where = f"charts[{idx}]"
        if not isinstance(chart, dict):
            errs.append(f"{where}: must be an object")
            continue
        allowed = {"type", "title", "source", "labels", "series", "notes"}
        extra = sorted(set(chart) - allowed)
        if extra:
            errs.append(f"{where}: unexpected key(s): {', '.join(extra)}")
        for req in ("type", "title", "source", "labels", "series"):
            if req not in chart:
                errs.append(f"{where}: missing '{req}'")
        ctype = chart.get("type")
        if ctype not in CHART_TYPES:
            errs.append(f"{where}: 'type' must be one of {', '.join(CHART_TYPES)} (got {ctype!r})")
        if "title" in chart:
            _check_str(errs, chart, "title", where, max_len=200)
        if "source" in chart:
            _check_str(errs, chart, "source", where, max_len=200)
        labels = chart.get("labels")
        if not isinstance(labels, list) or not 1 <= len(labels) <= 30:
            errs.append(f"{where}: 'labels' must be a list of 1-30 strings")
            labels = []
        elif not all(isinstance(l, str) and l for l in labels):
            errs.append(f"{where}: every label must be a non-empty string")
        series = chart.get("series")
        if not isinstance(series, list) or not 1 <= len(series) <= 4:
            errs.append(f"{where}: 'series' must be a list of 1-4 items")
            series = []
        for s_idx, ser in enumerate(series, 1):
            s_where = f"{where} series[{s_idx}]"
            if not isinstance(ser, dict):
                errs.append(f"{s_where}: must be an object")
                continue
            extra = sorted(set(ser) - {"name", "values", "unit"})
            if extra:
                errs.append(f"{s_where}: unexpected key(s): {', '.join(extra)}")
            for req in ("name", "values"):
                if req not in ser:
                    errs.append(f"{s_where}: missing '{req}'")
            if "name" in ser:
                _check_str(errs, ser, "name", s_where, max_len=120)
            if "unit" in ser and not isinstance(ser["unit"], str):
                errs.append(f"{s_where}: 'unit' must be a string")
            values = ser.get("values")
            if not isinstance(values, list) or len(values) != len(labels):
                errs.append(
                    f"{s_where}: 'values' must be a list with exactly {len(labels)} "
                    f"number(s) to match labels (got {len(values) if isinstance(values, list) else 'non-list'})"
                )
            elif not all(_is_num(v) for v in values):
                errs.append(f"{s_where}: every value must be a number")

    # stats -----------------------------------------------------------------
    stats = data["stats"]
    if not isinstance(stats, dict) or set(stats) != {"searches", "pages_opened"}:
        errs.append("report.json: 'stats' must be an object with keys 'searches', 'pages_opened'")
    elif not (_is_int(stats["searches"]) and _is_int(stats["pages_opened"])):
        errs.append("report.json: 'stats' values must be integers")

    # citation integrity (needs sources) -------------------------------------
    if sources:
        valid_ns = set(range(1, len(sources) + 1))
        cited: set[int] = set()
        texts = [data.get("summary", "") if isinstance(data.get("summary"), str) else ""]
        for sec in sections:
            if isinstance(sec, dict) and isinstance(sec.get("body"), str):
                texts.append(sec["body"])
        for chart in charts:
            if isinstance(chart, dict) and isinstance(chart.get("source"), str):
                texts.append(chart["source"])
        for text in texts:
            for m in _CITATION_RE.finditer(text):
                cited.add(int(m.group(1)))
        dangling = sorted(cited - valid_ns)
        if dangling:
            listed = ", ".join(f"[{n}]" for n in dangling)
            errs.append(
                f"report.json: citation marker(s) {listed} appear in the text but have no "
                f"matching source (sources are numbered 1..{len(sources)})"
            )
        for idx, sec in enumerate(sections, 1):
            if not isinstance(sec, dict):
                continue
            cites = sec.get("citations")
            if isinstance(cites, list):
                bad = sorted({n for n in cites if _is_int(n)} - valid_ns)
                if bad:
                    errs.append(
                        f"sections[{idx}]: 'citations' reference(s) "
                        f"{', '.join(str(n) for n in bad)} do not exist in sources"
                    )

    # inline visuals ({{chart:N}} tokens + markdown image lines) -------------
    asset_urls = {
        a.get("url") for a in assets
        if isinstance(a, dict) and isinstance(a.get("url"), str)
    }
    placed: dict[int, int] = {}
    image_count = 0
    for idx, sec in enumerate(sections, 1):
        if not isinstance(sec, dict) or not isinstance(sec.get("body"), str):
            continue
        where = f"sections[{idx}]"
        body = sec["body"]
        for line in body.split("\n"):
            token = _CHART_TOKEN_RE.match(line)
            if token:
                n = int(token.group(1))
                if not 1 <= n <= len(charts):
                    errs.append(
                        f"{where}: '{{{{chart:{n}}}}}' is out of range "
                        f"(charts has {len(charts)} entries)"
                    )
                elif n in placed:
                    errs.append(
                        f"{where}: chart {n} is placed more than once "
                        f"(first in sections[{placed[n]}])"
                    )
                else:
                    placed[n] = idx
                continue
            if "{{chart:" in line:
                errs.append(
                    f"{where}: a '{{{{chart:N}}}}' token must sit alone on its own line"
                )
            img = _IMAGE_LINE_RE.match(line.strip())
            if img:
                image_count += 1
                if img.group(2) not in asset_urls:
                    errs.append(
                        f"{where}: image URL is not listed in assets[] — it would "
                        f"not be mirrored; add it to assets with a caption"
                    )
        body_images = body.count("![")
        line_images = sum(
            1 for line in body.split("\n") if _IMAGE_LINE_RE.match(line.strip())
        )
        if body_images > line_images:
            errs.append(
                f"{where}: every '![caption](url)' must sit alone on its own line"
            )
    if image_count > 8:
        errs.append(
            f"report.json: at most 8 inline images per report (found {image_count})"
        )
    return errs


def derive_stats(events_path: Path) -> dict | None:
    """Re-derive tool counts from the runner's events.jsonl (not agent self-report)."""
    counts = {"searches": 0, "pages": 0, "shell_calls": 0}
    seen_any = False
    try:
        with open(events_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except Exception:
                    continue
                # Pages are fetched inside `execute` scripts, which list their calls.
                if event.get("type") == "session.tool.success":
                    meta = (event.get("data") or {}).get("metadata") or {}
                    counts["pages"] += sum(c.get("tool") == "fetch" for c in meta.get("toolCalls") or [])
                    continue
                if event.get("type") != "session.tool.input.started":
                    continue
                seen_any = True
                name = (event.get("data") or {}).get("name")
                if name == "websearch":
                    counts["searches"] += 1
                elif name == "shell":
                    counts["shell_calls"] += 1
    except OSError:
        return None
    return counts if seen_any else None


# ------------------------------------------------------------- markdown-lite

_INLINE_RE = re.compile(
    r"(`[^`\n]+`)"
    r"|\*\*(\S[^*\n]*?\S|\S)\*\*"
    r"|(\*(\S[^*\n]*?\S|\S)\*)"
    r"|(\[[^\]\n]+\]\(https?://[^\s)]+\))"
)


def _inline(text: str) -> str:
    out: list[str] = []
    pos = 0
    for m in _INLINE_RE.finditer(text):
        out.append(text[pos:m.start()])
        tok = m.group(0)
        if tok.startswith("`"):
            out.append(f"<code>{tok[1:-1]}</code>")
        elif tok.startswith("**"):
            out.append(f"<strong>{m.group(2)}</strong>")
        elif tok.startswith("["):
            mm = re.match(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)$", tok)
            if mm:
                out.append(
                    f'<a href="{mm.group(2)}" rel="noopener noreferrer" target="_blank">{mm.group(1)}</a>'
                )
            else:
                out.append(tok)
        else:
            out.append(f"<em>{m.group(4)}</em>")
        pos = m.end()
    out.append(text[pos:])
    return "".join(out)


_BLOCK_START_RE = re.compile(
    r"^(#{1,4}\s|```|\s*[-*]\s|\s*\d+[.)]\s|&gt;\s?|!\[[^\]]*\]\()"
)

_IMAGE_LINE_RE = re.compile(r"^!\[([^\]\n]*)\]\((https?://[^\s)]+)\)$")
_CHART_TOKEN_RE = re.compile(r"^\s*\{\{chart:(\d{1,2})\}\}\s*$")


def md_html(text: str | None, image_map: dict[str, str] | None = None) -> str:
    """Markdown-subset -> HTML.  html.escape() runs FIRST; no raw HTML passes."""
    if not text or not text.strip():
        return ""
    safe = html.escape(text.strip())
    lines = safe.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            lang = html.escape(line.strip()[3:].strip() or "text")
            buf: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1  # closing fence (or EOF)
            out.append(f'<pre class="code"><span class="code-lang">{lang}</span><code>'
                       f'{"".join(buf)}</code></pre>')
            continue
        if not line.strip():
            i += 1
            continue
        img = _IMAGE_LINE_RE.match(line.strip())
        if img:
            caption, url = img.group(1).strip(), img.group(2)
            src = (image_map or {}).get(url, url)
            fallback = (
                f' onerror="this.onerror=null;this.src=\'{url}\'"'
                if src != url else ""
            )
            cap_html = f"<figcaption>{_inline(caption)}</figcaption>" if caption else ""
            out.append(
                f'<figure class="fig"><img src="{src}"{fallback} '
                f'alt="{caption}" loading="lazy">{cap_html}</figure>'
            )
            i += 1
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            level = min(len(m.group(1)) + 2, 5)
            out.append(f"<h{level}>{_inline(m.group(2).strip())}</h{level}>")
            i += 1
            continue
        if re.match(r"^&gt;\s?", line):
            buf = []
            while i < len(lines) and re.match(r"^&gt;\s?", lines[i]):
                buf.append(re.sub(r"^&gt;\s?", "", lines[i]))
                i += 1
            out.append(f"<blockquote>{_inline(' '.join(buf).strip())}</blockquote>")
            continue
        if re.match(r"^\s*[-*]\s+", line):
            items = []
            while i < len(lines) and re.match(r"^\s*[-*]\s+", lines[i]):
                items.append(re.sub(r"^\s*[-*]\s+", "", lines[i]).strip())
                i += 1
            out.append("<ul>" + "".join(f"<li>{_inline(it)}</li>" for it in items) + "</ul>")
            continue
        if re.match(r"^\s*\d+[.)]\s+", line):
            items = []
            while i < len(lines) and re.match(r"^\s*\d+[.)]\s+", lines[i]):
                items.append(re.sub(r"^\s*\d+[.)]\s+", "", lines[i]).strip())
                i += 1
            out.append("<ol>" + "".join(f"<li>{_inline(it)}</li>" for it in items) + "</ol>")
            continue
        buf = [line.strip()]
        i += 1
        while i < len(lines) and lines[i].strip() and not _BLOCK_START_RE.match(lines[i]):
            buf.append(lines[i].strip())
            i += 1
        out.append(f"<p>{_inline(' '.join(buf))}</p>")
    return "\n".join(out)


# ------------------------------------------------------------------ renderer

_esc = html.escape


def _format_duration(seconds: float) -> str:
    s = int(round(seconds))
    if s >= 3600:
        return f"{s // 3600}h {(s % 3600) // 60}m"
    if s >= 60:
        return f"{s // 60}m {s % 60}s"
    return f"{s}s"


def _json_for_script(data) -> str:
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")


def _fmt_num(value) -> str:
    v = float(value)
    if v == int(v):
        return f"{int(v):,}"
    return f"{v:,.1f}"


def _insight(chart: dict) -> tuple[str, str]:
    """Deterministic headline badge derived from the chart's own numbers."""
    ctype = chart["type"]
    series = chart.get("series") or []
    labels = chart.get("labels") or []
    if not series or not labels:
        return "", ""

    def vals(s):
        return [float(v) for v in (s.get("values") or [])]

    if ctype in ("line", "area", "stacked-area"):
        v = vals(series[0])
        if len(v) >= 2 and v[0] != 0:
            delta = (v[-1] - v[0]) / abs(v[0]) * 100
            arrow = "▲" if delta >= 0 else "▼"
            cls = "up" if delta >= 0 else "down"
            return f"{arrow} {delta:+.0f}% {labels[0]}→{labels[-1]}", cls
        if v:
            peak = max(range(len(v)), key=lambda i: v[i])
            return f"peak {labels[peak]}", "up"
    if ctype == "bar" and len(series) == 1:
        v = vals(series[0])
        total = sum(v)
        if v and total:
            top = max(range(len(v)), key=lambda i: v[i])
            return f"top: {labels[top]} · {v[top] / total * 100:.0f}% of total", ""
    if ctype == "doughnut" and series:
        v = vals(series[0])
        total = sum(v)
        if total:
            top = max(range(len(v)), key=lambda i: v[i])
            return f"{labels[top]}: {v[top] / total * 100:.0f}% share", "up"
    if ctype == "radar" and series:
        v = vals(series[0])
        if v:
            top = max(range(len(v)), key=lambda i: v[i])
            return f"strongest: {labels[top]}", ""
    if ctype == "mixed-bar-line" and len(series) > 1:
        v = vals(series[1])
        if len(v) >= 2 and v[0] != 0:
            delta = (v[-1] - v[0]) / abs(v[0]) * 100
            arrow = "▲" if delta >= 0 else "▼"
            cls = "up" if delta >= 0 else "down"
            return f"{arrow} {delta:+.0f}% {series[1]['name']} {labels[0]}→{labels[-1]}", cls
    return "", ""


def _ranked_bars(chart: dict) -> str:
    """Tuned viz: single-series bars with few labels -> ranked HTML bars."""
    series = chart["series"][0]
    unit = _esc(series.get("unit", ""))
    unit_html = f'<span class="u">{unit}</span>' if unit else ""
    items = sorted(zip(chart["labels"], series["values"]), key=lambda kv: kv[1], reverse=True)
    peak = max((value for _, value in items), default=0)
    rows = []
    for label, value in items:
        pct = (value / peak * 100) if peak else 0
        rows.append(
            f'<div class="rb-row"><span class="rb-label">{_esc(str(label))}</span>'
            f'<div class="rb-track"><div class="rb-fill" style="width:{pct:.1f}%"></div></div>'
            f'<span class="rb-val">{_fmt_num(value)}{unit_html}</span></div>'
        )
    return f'<div class="rb">{"".join(rows)}</div>'


def _ring_gauge(chart: dict) -> str:
    """Tuned viz: single-value doughnut -> SVG ring gauge."""
    series = chart["series"][0]
    unit = _esc(series.get("unit", ""))
    return (
        '<div class="gauge">'
        f'<div class="gv">{_fmt_num(series["values"][0])}<span class="u">{unit}</span></div>'
        f'<div class="gl">{_esc(str(chart["labels"][0]))}</div></div>'
    )


def _uses_canvas(chart: dict) -> bool:
    """Canvas + Chart.js only when the data genuinely needs a full plot."""
    ctype = chart["type"]
    if ctype == "bar" and len(chart["series"]) == 1 and len(chart["labels"]) <= 8:
        return False
    if ctype == "doughnut" and len(chart["series"]) == 1 and len(chart["labels"]) == 1:
        return False
    return True


def _chart_card(chart: dict, idx: int, *, featured: bool = False,
                inline: bool = False) -> str:
    ctype = chart["type"]
    title = _esc(chart["title"])
    insight, icls = _insight(chart)
    insight_html = f'<span class="ins {icls}">{_esc(insight)}</span>' if insight else ""
    m = re.match(r"^\[(\d{1,3})\]", chart["source"])
    if m:
        src_html = f'<span class="src"><a href="#src-{m.group(1)}">{_esc(chart["source"])}</a></span>'
    else:
        src_html = f'<span class="src"><span>{_esc(chart["source"])}</span></span>'
    unit = ((chart.get("series") or [{}])[0].get("unit") or "") if chart.get("series") else ""
    unit_html = f'<span class="unit">{_esc(unit)}</span>' if unit else ""
    notes = _esc(chart.get("notes", "")) if chart.get("notes") else ""
    notes_html = f'<span class="unit">{notes}</span>' if notes else ""
    if _uses_canvas(chart):
        viz = (f'<div class="cc-wrap t-{ctype}"><canvas data-chart="{idx}" id="chart-{idx}" '
               f'role="img" aria-label="{title}"></canvas></div>')
    elif ctype == "doughnut":
        viz = _ring_gauge(chart)
    else:
        viz = _ranked_bars(chart)
    return (
        f'<figure class="cc{" inline" if inline else ""}" data-chart="{idx}">'
        f'<figcaption class="cc-h"><span class="ck">CHART {idx:02d}</span>{title}</figcaption>'
        f'<div class="cc-meta">{insight_html}{src_html}{unit_html}{notes_html}</div>'
        f"{viz}</figure>"
    )


def _asset_grid(assets: list[dict], meta: dict) -> str:
    """Inner gallery grid (no section wrapper; callers place it in a pane)."""
    if not assets:
        return ""
    cards = []
    for idx, asset in enumerate(assets, 1):
        url = _esc(asset["url"], quote=True)
        caption = _esc(asset["caption"])
        local = asset.get("local")
        if local:
            # Absolute path: works no matter which URL form serves the page.
            src = _esc(
                f"/reports/{meta['id']}/assets/{local}?k={meta.get('view_key', '')}",
                quote=True,
            )
            fallback = f' onerror="this.onerror=null;this.src=\'{url}\'"'
        else:
            src = url
            fallback = ""
        cards.append(
            f'<figure class="asset"><img src="{src}"{fallback} alt="{caption}" loading="lazy">'
            f"<figcaption>{caption}</figcaption></figure>"
        )
    return f'<div class="assets">{"".join(cards)}</div>'


def _statline(stats: dict, n_sources: int, meta: dict) -> str:
    duration = stats.get("duration_s")
    dur = _format_duration(duration) if isinstance(duration, (int, float)) else "—"
    parts = [
        ("sources", n_sources),
        ("searches", stats.get("searches", 0)),
        ("pages", stats.get("pages", 0)),
        ("shell", stats.get("shell_calls", 0)),
    ]
    items = [
        f'<span class="s"><b>{value}</b><span class="lab">{label}</span></span>'
        for label, value in parts
    ]
    items.append(f'<span class="s"><b>{dur}</b><span class="lab">runtime</span></span>')
    items.append(
        f'<span class="s"><b>{_esc(meta.get("model", "unknown"))}</b>'
        f'<span class="lab">model</span></span>'
    )
    return f'<div class="statline">{"".join(items)}</div>'


def _truncate(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _asset_map(assets: list[dict], meta: dict) -> dict[str, str]:
    """Escaped image URL -> src to embed (mirrored capability path or hotlink).

    Keys use the same html.escape() form md_html sees, so lookups match.
    """
    mapping: dict[str, str] = {}
    for asset in assets:
        url = asset.get("url")
        if not isinstance(url, str):
            continue
        local = asset.get("local")
        if local:
            mapping[html.escape(url)] = (
                f"/reports/{meta['id']}/assets/{local}?k={meta.get('view_key', '')}"
            )
        else:
            mapping[html.escape(url)] = url
    return mapping


def _section_html(body: str, charts: list[dict], image_map: dict[str, str],
                  used_charts: set[int]) -> str:
    """Render a section body with inline visuals.

    A line consisting of {{chart:N}} places charts[N-1] inline at that point;
    standalone image lines (![caption](url)) become figures. Chunk boundaries
    only split on chart tokens, so paragraph grouping inside md_html stays
    intact.
    """
    chunks: list[tuple[str, str | int]] = []
    buf: list[str] = []
    for line in body.split("\n"):
        m = _CHART_TOKEN_RE.match(line)
        if m:
            chunks.append(("md", "\n".join(buf)))
            buf = []
            n = int(m.group(1))
            if 1 <= n <= len(charts):
                used_charts.add(n - 1)
                chunks.append(("chart", n - 1))
            continue
        buf.append(line)
    chunks.append(("md", "\n".join(buf)))

    parts: list[str] = []
    for kind, value in chunks:
        if kind == "md":
            if isinstance(value, str) and value.strip():
                parts.append(md_html(value, image_map))
        else:
            parts.append(_chart_card(charts[int(value)], int(value), inline=True))
    return "".join(parts)


def render_report(data: dict, meta: dict) -> str:
    """Deterministically render the vim-terminal report from report.json."""
    template = _load_template("report.html")
    sections = data.get("sections") or []
    findings = data.get("key_findings") or []
    sources = data.get("sources") or []
    charts = data.get("charts") or []
    assets = data.get("assets") or []
    stats = meta.get("stats") or {}
    question = _esc(data.get("question", ""))

    # ---- brief + findings ---------------------------------------------------
    brief_md = md_html(data.get("summary"))
    raw_summary = data.get("summary") or ""
    if len(raw_summary) > 480:
        brief_html = (
            '<details class="fold"><summary>'
            '<span class="ftitle">the brief</span>'
            f'<span class="flen">{len(raw_summary)} chars · folded</span></summary>'
            f'<div class="fold-b md">{brief_md}</div></details>'
        )
    else:
        brief_html = f'<div class="md">{brief_md}</div>'

    qf = "".join(
        f'<li><span class="n">{i:02d}</span><span>{_esc(f)}</span></li>'
        for i, f in enumerate(findings, 1)
    )
    findings_html = (
        '<div class="panel"><div class="panel-h"><span class="tag">// FINDINGS</span>'
        f'<span class="rule"></span><span>{len(findings)} items</span></div>'
        f'<ul class="qf">{qf}</ul></div>'
    ) if findings else ""

    # ---- sections first: inline visuals decide the cockpit layout ----------
    image_map = _asset_map(assets, meta)
    used_charts: set[int] = set()
    used_asset_urls: set[str] = set()
    section_panes: list[str] = []
    section_nav: list[tuple[str, str, str]] = []
    for i, sec in enumerate(sections, 1):
        body = sec.get("body") or ""
        for line in body.split("\n"):
            im = _IMAGE_LINE_RE.match(line.strip())
            if im:
                used_asset_urls.add(html.escape(im.group(2)))
        body_html = _section_html(body, charts, image_map, used_charts)
        open_attr = " open" if len(body) <= 700 else ""
        ns = sec.get("citations") or []
        cites = (
            '<div class="cites">'
            + "".join(f'<a href="#src-{n}">[{n}]</a>' for n in ns[:20])
            + "</div>"
        ) if ns else ""
        section_panes.append(
            f'<section id="pane-sec-{i}">'
            f'<details class="fold"{open_attr}>'
            f'<summary><span class="fnum">{i:02d}</span>'
            f'<span class="ftitle">{_esc(sec["title"])}</span>'
            f'<span class="flen">{len(body)} chars</span></summary>'
            f'<div class="fold-b md">{body_html}</div>{cites}'
            "</details></section>"
        )
        section_nav.append((f"pane-sec-{i}", f"{i:02d}", sec["title"]))

    # ---- cockpit ------------------------------------------------------------
    featured_idx = -1
    if charts:
        trend = [i for i, c in enumerate(charts) if c["type"] in ("line", "area", "stacked-area")]
        # Prefer an unplaced trend chart, then any unplaced chart, so the
        # highlight does not duplicate an inline figure.
        pool = (
            [i for i in trend if i not in used_charts]
            or [i for i in range(len(charts)) if i not in used_charts]
            or trend
            or [0]
        )
        featured_idx = max(pool, key=lambda i: len(charts[i]["labels"]))
    featured_html = _chart_card(charts[featured_idx], featured_idx, featured=True) if featured_idx >= 0 else (
        '<div class="md">no quantitative series found in the sources for this topic.</div>'
    )

    cockpit_panels = (
        '<div class="duo">'
        '<div class="panel"><div class="panel-h"><span class="tag">// BRIEF</span>'
        '<span class="rule"></span></div>'
        f'<div class="panel-b">{brief_html}</div></div>'
        '<div class="panel"><div class="panel-h"><span class="tag">// FEATURED</span>'
        '<span class="rule"></span></div>'
        f'<div class="panel-b">{featured_html}</div></div>'
        "</div>"
    )

    cockpit = (
        '<section id="pane-cockpit">'
        f'<div class="prompt"><span class="dollar">$</span> deep-research --question '
        f'<span class="q">&quot;{question}&quot;</span><span class="cursor"></span></div>'
        f"{_statline(stats, len(sources), meta)}"
        f"{cockpit_panels}"
        f"{findings_html}</section>"
    )

    # ---- appendix: visuals the agent left unplaced --------------------------
    cockpit_used = {featured_idx} if featured_idx >= 0 else set()
    leftover_charts = [
        i for i in range(len(charts)) if i not in used_charts and i not in cockpit_used
    ]
    leftover_assets = [
        a for a in assets if html.escape(a["url"]) not in used_asset_urls
    ]
    appendix_html = ""
    if leftover_charts or leftover_assets:
        cards = "".join(_chart_card(charts[i], i) for i in leftover_charts)
        data_panel = (
            '<div class="panel"><div class="panel-h"><span class="tag">// DATA</span>'
            f'<span class="rule"></span><span>{len(leftover_charts)} charts</span></div>'
            f'<div class="panel-b"><div class="charts{" two" if len(leftover_charts) > 1 else ""}">{cards}</div></div></div>'
        ) if leftover_charts else ""
        imagery_panel = (
            '<div class="panel"><div class="panel-h"><span class="tag">// IMAGERY</span>'
            f'<span class="rule"></span></div><div class="panel-b">{_asset_grid(leftover_assets, meta)}</div></div>'
        ) if leftover_assets else ""
        appendix_html = (
            f'<section id="pane-appendix">{data_panel}{imagery_panel}</section>'
        )

    # ---- sources ------------------------------------------------------------
    src_items = []
    for src in sources:
        try:
            domain = re.sub(r"^https?://", "", src["url"]).split("/")[0]
        except Exception:
            domain = ""
        src_items.append(
            f'<li id="src-{src["n"]}" class="srcs-item"><span class="n">{src["n"]:02d}</span>'
            f'<span class="dom">{_esc(domain)}</span>'
            f'<span class="t"><a href="{_esc(src["url"], quote=True)}" rel="noopener noreferrer" '
            f'target="_blank">{_esc(_truncate(src["title"], 72))}</a></span></li>'
        )
    sources_pane = (
        '<section id="pane-sources">'
        '<div class="panel"><div class="panel-h"><span class="tag">// SOURCES</span>'
        f'<span class="rule"></span><span>{len(sources)} refs</span></div>'
        f'<ul class="srcs">{"".join(src_items)}</ul></div></section>'
    )

    panes = [cockpit] + section_panes + ([appendix_html] if appendix_html else []) + [sources_pane]
    nav = [("pane-cockpit", "00", "cockpit")]
    nav.extend(section_nav)
    if appendix_html:
        nav.append(("pane-appendix", "APP", "appendix"))
    nav.append(("pane-sources", "SRC", "sources"))

    tabs = "".join(
        f'<a href="#{pid}"><span class="n">{tag}</span><span class="t">{_esc(label)}</span></a>'
        for pid, tag, label in nav
    )

    chart_js = _load_vendor()
    payload = _json_for_script({"report": data, "meta": meta})
    replacements = {
        "<!--@TITLE@-->": _esc(data.get("question", "Deep Research Report")),
        "<!--@TB_Q@-->": _esc(_truncate(data.get("question", ""), 64)),
        "<!--@DATE@-->": _esc(data.get("date", "")),
        "<!--@INDEX_URL@-->": _esc(
            f"/reports?k={meta.get('view_key', '')}", quote=True
        ),
        "<!--@PANES@-->": "\n".join(panes),
        "<!--@TABS@-->": tabs,
        "<!--@RUN_ID@-->": _esc(meta.get("id", "")),
        "<!--@GENERATED@-->": _esc(
            datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        ),
        "__REPORT_JSON__": payload,
        "__CHART_JS__": chart_js,
    }
    out = template
    for token, value in replacements.items():
        out = out.replace(token, value)
    if "<!--@" in out or "__REPORT_JSON__" in out or "__CHART_JS__" in out:
        raise RuntimeError("unreplaced template token in report render")
    return out


def _index_card(entry: dict) -> str:
    status = entry.get("status", "unknown")
    status_class = "ok" if status == "ready" else ("warn" if status == "running" else "bad")
    duration = entry.get("duration_s")
    dur = _format_duration(duration) if isinstance(duration, (int, float)) else ""
    stats = entry.get("stats") or {}
    chips = [
        f'<span class="chip">{_esc(entry.get("created", "")[:16].replace("T", " "))}</span>',
    ]
    if dur:
        chips.append(f'<span class="chip">{_esc(dur)}</span>')
    if entry.get("status") == "ready":
        chips.append(f'<span class="chip">{entry.get("sources", 0)} sources</span>')
        if entry.get("charts"):
            chips.append(f'<span class="chip">{entry["charts"]} charts</span>')
    actions = ""
    if status == "ready":
        view = _esc(entry.get("view_url", "#"), quote=True)
        actions = (
            f'<div class="card-actions"><a class="btn" href="{view}">OPEN REPORT</a>'
            f'<button class="btn danger" data-id="{_esc(entry["id"])}" data-q="{_esc(entry.get("question", ""), quote=True)}">'
            f"DELETE</button></div>"
        )
    return (
        f'<article class="run-card reveal" data-id="{_esc(entry["id"])}">'
        f'<div class="run-head"><span class="status {status_class}">{_esc(status.upper())}</span>'
        f'<span class="run-id">{_esc(entry["id"])}</span></div>'
        f'<h3 class="run-q">{_esc(entry.get("question", ""))}</h3>'
        f'<div class="chip-row">{"".join(chips)}</div>'
        f"{actions}</article>"
    )


def render_index(entries: list[dict], *, ttl_days: float = 7) -> str:
    template = _load_template("index.html")
    if entries:
        body = f'<div class="run-grid">{"".join(_index_card(e) for e in entries)}</div>'
    else:
        body = (
            '<div class="empty"><div class="empty-glyph">&gt;_</div>'
            "<p>No research reports yet.</p>"
            "<p class='mut'>Completed researches appear here.</p></div>"
        )
    out = template.replace("<!--@CARDS@-->", body)
    out = out.replace("<!--@COUNT@-->", str(len(entries)))
    out = out.replace("<!--@TTL_DAYS@-->", str(int(ttl_days)))
    if "<!--@" in out:
        raise RuntimeError("unreplaced template token in index render")
    return out


def build_markdown(data: dict, html_url: str) -> str:
    """The bounded markdown digest the MCP tool returns into the chat."""
    lines = [f"# Deep Research: {data.get('question', '')}", ""]
    lines += [data.get("summary", "").strip(), "", "## Key findings", ""]
    for f in data.get("key_findings") or []:
        lines.append(f"- {f}")
    lines.append("")
    for sec in data.get("sections") or []:
        lines.append(f"### {sec.get('title', '')}")
        lines.append(sec.get("body", "").strip())
        lines.append("")
    lines.append("## Sources")
    for src in data.get("sources") or []:
        lines.append(f"{src['n']}. {src.get('title', '')} — {src.get('url', '')}")
    lines.append("")
    lines.append("---")
    lines.append(f"Full HTML report: {html_url}")
    text = "\n".join(lines)
    limit = 30000
    if len(text) > limit:
        text = text[:limit] + "\n\n…(truncated)"
    return text


# ------------------------------------------------------------ template cache

_templates: dict[str, str] = {}
_chart_js_cache: str | None = None


def _load_template(name: str) -> str:
    if name not in _templates:
        path = TEMPLATE_DIR / name
        _templates[name] = path.read_text(encoding="utf-8")
    return _templates[name]


def _load_vendor() -> str:
    global _chart_js_cache
    if _chart_js_cache is None:
        _chart_js_cache = VENDOR_CHART_JS.read_text(encoding="utf-8")
        if "</script" in _chart_js_cache:
            raise RuntimeError("vendored chart.umd.js contains </script>; cannot inline")
    return _chart_js_cache
