"""Offline unit tests for the deep-research service.

Stdlib unittest only; no model server, no network, no bun:
  * validate_report / derive_stats contract
  * md_html escaping + markdown subset
  * render_report / render_index determinism + offline inlining
  * repair-driver loop over a fake runner process
  * HTTP layer (auth, research, report viewing, delete, TTL sweep)
  * startup checks

Run: python3 test_app.py
"""

from __future__ import annotations

import copy
import http.client
import io
import json
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import app  # noqa: E402
import report  # noqa: E402

_PROXY_ENV_KEYS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                   "NO_PROXY", "no_proxy")


def _set_proxy_env(testcase, **kv):
    """Replace the proxy env vars for one test; restore exactly after."""
    saved = {k: os.environ.get(k) for k in _PROXY_ENV_KEYS}
    for key in _PROXY_ENV_KEYS:
        os.environ.pop(key, None)
    os.environ.update(kv)

    def restore():
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    testcase.addCleanup(restore)


def valid_report() -> dict:
    return {
        "schema_version": 1,
        "question": "What drives adoption of X?",
        "date": "2026-12-01",
        "summary": "Short answer with a citation [1].",
        "sections": [
            {"title": "First", "body": "Body prose with numbers [1].", "citations": [1]},
            {"title": "Second", "body": "More prose.", "citations": [1]},
        ],
        "key_findings": ["Finding one", "Finding two"],
        "sources": [
            {"n": 1, "title": "Example Source", "url": "https://example.com/a"},
            {"n": 2, "title": "Second Source", "url": "https://example.com/b"},
        ],
        "assets": [],
        "charts": [
            {"type": "line", "title": "Growth", "source": "[1]", "labels": ["2024", "2025"],
             "series": [{"name": "share", "values": [3, 5], "unit": "%"}]},
            {"type": "bar", "title": "Bars", "source": "[2]", "labels": ["a", "b", "c"],
             "series": [{"name": "count", "values": [1, 2, 3]}]},
        ],
        "stats": {"searches": 3, "pages_opened": 2},
    }


# ------------------------------------------------------------ validate_report


class ValidateReport(unittest.TestCase):
    def test_valid_report_passes(self):
        self.assertEqual(report.validate_report(valid_report()), [])

    def test_every_chart_type_is_accepted(self):
        data = valid_report()
        types = ["line", "bar", "doughnut", "radar", "area", "stacked-area", "mixed-bar-line"]
        data["charts"] = [
            {"type": t, "title": t, "source": "[1]", "labels": ["x", "y"],
             "series": [{"name": "s", "values": [1, 2]}]}
            for t in types
        ]
        self.assertEqual(report.validate_report(data), [])

    def test_empty_charts_is_valid(self):
        data = valid_report()
        data["charts"] = []
        self.assertEqual(report.validate_report(data), [])

    def test_non_object_rejected(self):
        self.assertEqual(len(report.validate_report([1, 2])), 1)

    def test_extra_top_key_rejected(self):
        data = valid_report()
        data["extra"] = 1
        errs = report.validate_report(data)
        self.assertTrue(any("extra" in e for e in errs), errs)

    def test_missing_top_key_rejected(self):
        data = valid_report()
        del data["sources"]
        errs = report.validate_report(data)
        self.assertTrue(any("missing" in e for e in errs), errs)

    def test_wrong_schema_version_rejected(self):
        data = valid_report()
        data["schema_version"] = 2
        errs = report.validate_report(data)
        self.assertTrue(any("schema_version" in e for e in errs), errs)

    def test_dangling_citation_rejected(self):
        data = valid_report()
        data["sections"][0]["body"] = "Claims something [7]."
        errs = report.validate_report(data)
        self.assertTrue(any("[7]" in e and "no matching source" in e for e in errs), errs)

    def test_section_citation_list_validated(self):
        data = valid_report()
        data["sections"][0]["citations"] = [9]
        errs = report.validate_report(data)
        self.assertTrue(any("do not exist in sources" in e for e in errs), errs)

    def test_chart_citation_in_source_field_validated(self):
        data = valid_report()
        data["charts"][0]["source"] = "[12]"
        errs = report.validate_report(data)
        self.assertTrue(any("[12]" in e for e in errs), errs)

    def test_series_labels_mismatch_rejected(self):
        data = valid_report()
        data["charts"][0]["series"][0]["values"] = [1, 2, 3]
        errs = report.validate_report(data)
        self.assertTrue(any("must be a list with exactly 2" in e for e in errs), errs)

    def test_non_numeric_values_rejected(self):
        data = valid_report()
        data["charts"][0]["series"][0]["values"] = [1, "2"]
        errs = report.validate_report(data)
        self.assertTrue(any("every value must be a number" in e for e in errs), errs)

    def test_non_string_date_rejected(self):
        data = valid_report()
        data["date"] = 20261201
        errs = report.validate_report(data)  # must not raise
        self.assertTrue(any("'date' must be YYYY-MM-DD" in e for e in errs), errs)

    def test_bad_chart_type_rejected(self):
        data = valid_report()
        data["charts"][0]["type"] = "pie3d"
        errs = report.validate_report(data)
        self.assertTrue(any("'type' must be one of" in e for e in errs), errs)

    def test_inline_chart_token_valid_and_accepted(self):
        data = valid_report()
        data["sections"][0]["body"] += "\n{{chart:2}}\n"
        self.assertEqual(report.validate_report(data), [])

    def test_inline_chart_token_out_of_range_rejected(self):
        data = valid_report()
        data["sections"][0]["body"] += "\n{{chart:9}}\n"
        errs = report.validate_report(data)
        self.assertTrue(any("out of range" in e for e in errs), errs)

    def test_duplicate_chart_placement_rejected(self):
        data = valid_report()
        data["sections"][0]["body"] += "\n{{chart:1}}\n"
        data["sections"][1]["body"] += "\n{{chart:1}}\n"
        errs = report.validate_report(data)
        self.assertTrue(any("placed more than once" in e for e in errs), errs)

    def test_chart_token_must_sit_alone(self):
        data = valid_report()
        data["sections"][0]["body"] += "\ntext {{chart:1}} more\n"
        errs = report.validate_report(data)
        self.assertTrue(any("alone on its own line" in e for e in errs), errs)

    def test_inline_image_must_be_listed_in_assets(self):
        data = valid_report()
        data["sections"][0]["body"] += "\n![](https://example.com/i.png)\n"
        errs = report.validate_report(data)
        self.assertTrue(any("not listed in assets[]" in e for e in errs), errs)

    def test_inline_image_listed_in_assets_accepted(self):
        data = valid_report()
        data["assets"] = [{"url": "https://example.com/i.png", "caption": "pic"}]
        data["sections"][0]["body"] += "\n![pic](https://example.com/i.png)\n"
        self.assertEqual(report.validate_report(data), [])

    def test_inline_image_must_sit_alone(self):
        data = valid_report()
        data["assets"] = [{"url": "https://example.com/i.png", "caption": "pic"}]
        data["sections"][0]["body"] += "\nsee ![pic](https://example.com/i.png) here\n"
        errs = report.validate_report(data)
        self.assertTrue(any("alone on its own line" in e for e in errs), errs)

    def test_source_numbering_gaps_rejected(self):
        data = valid_report()
        data["sources"][1]["n"] = 3
        errs = report.validate_report(data)
        self.assertTrue(any("1..N without gaps" in e for e in errs), errs)

    def test_non_http_source_url_rejected(self):
        data = valid_report()
        data["sources"][0]["url"] = "ftp://example.com/x"
        errs = report.validate_report(data)
        self.assertTrue(any("'url' must be an http(s) URL" in e for e in errs), errs)

    def test_bool_is_not_a_count(self):
        data = valid_report()
        data["stats"]["searches"] = True
        errs = report.validate_report(data)
        self.assertTrue(any("stats" in e for e in errs), errs)

    def test_too_many_assets_rejected(self):
        data = valid_report()
        data["assets"] = [
            {"url": f"https://example.com/{i}.png", "caption": "c"} for i in range(7)
        ]
        errs = report.validate_report(data)
        self.assertTrue(any("at most 6" in e for e in errs), errs)


# ----------------------------------------------------------------- derive_stats


class DeriveStats(unittest.TestCase):
    def test_counts_from_events(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "events.jsonl"
            lines = [
                {"type": "session.tool.input.started", "data": {"name": "websearch"}},
                {"type": "session.tool.input.started", "data": {"name": "websearch"}},
                {"type": "session.tool.input.ended", "data": {"name": "websearch"}},
                {"type": "session.tool.input.started", "data": {"name": "execute"}},
                {"type": "session.tool.success", "data": {"metadata": {"toolCalls": [{"tool": "fetch"}]}}},
                {"type": "session.tool.input.started", "data": {"name": "shell"}},
                {"type": "session.step.started"},
                "not json at all",
            ]
            path.write_text("\n".join(json.dumps(l) if isinstance(l, dict) else l for l in lines))
            stats = report.derive_stats(path)
            self.assertEqual(stats, {"searches": 2, "pages": 1, "shell_calls": 1})

    def test_missing_file_is_none(self):
        self.assertIsNone(report.derive_stats(Path("/nonexistent/events.jsonl")))

    def test_no_tool_events_is_none(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "events.jsonl"
            path.write_text(json.dumps({"type": "session.step.started"}) + "\n")
            self.assertIsNone(report.derive_stats(path))


# ------------------------------------------------------------------ md_html


class MdHtml(unittest.TestCase):
    def test_raw_html_is_escaped(self):
        out = report.md_html("<script>alert(1)</script>")
        self.assertNotIn("<script>alert", out)
        self.assertIn("&lt;script&gt;", out)

    def test_javascript_link_not_converted(self):
        out = report.md_html("[click](javascript:alert(1))")
        self.assertNotIn("<a href", out)

    def test_https_link_converted(self):
        out = report.md_html("see [docs](https://example.com/a?b=1).")
        self.assertIn('<a href="https://example.com/a?b=1"', out)
        self.assertIn('rel="noopener noreferrer"', out)

    def test_bold_italic_code(self):
        out = report.md_html("**bold** and *italic* and `code`")
        self.assertIn("<strong>bold</strong>", out)
        self.assertIn("<em>italic</em>", out)
        self.assertIn("<code>code</code>", out)

    def test_math_asterisks_not_italic(self):
        out = report.md_html("compute 5 * 3 * 2 times")
        self.assertNotIn("<em>", out)

    def test_lists(self):
        out = report.md_html("- a\n- b")
        self.assertIn("<ul>", out)
        self.assertIn("<li>a</li>", out)
        out = report.md_html("1. a\n2. b")
        self.assertIn("<ol>", out)
        self.assertIn("<li>b</li>", out)

    def test_headings_map_below_page_levels(self):
        out = report.md_html("## Sub")
        self.assertIn("<h4>Sub</h4>", out)

    def test_code_fence(self):
        out = report.md_html("```python\nprint(1)\n```")
        self.assertIn('class="code"', out)
        self.assertIn("<code>print(1)</code>", out)

    def test_blockquote(self):
        out = report.md_html("> quoted line")
        self.assertIn("<blockquote>", out)

    def test_empty(self):
        self.assertEqual(report.md_html(""), "")
        self.assertEqual(report.md_html(None), "")


# ------------------------------------------------------------------ renderer


class Renderer(unittest.TestCase):
    def setUp(self):
        self.data = valid_report()
        self.meta = {
            "id": "dr-test", "view_key": "KEY123", "model": "qwen4-35b#xhigh",
            "stats": {"searches": 6, "pages": 4, "shell_calls": 7, "duration_s": 628.7},
        }

    def render(self):
        return report.render_report(self.data, self.meta)

    def test_tokens_all_replaced(self):
        out = self.render()
        self.assertNotIn("<!--@", out)
        self.assertNotIn("__CHART_JS__", out)
        self.assertNotIn("__REPORT_JSON__", out)

    def test_chartjs_inlined_offline(self):
        out = self.render()
        self.assertIn("Chart.js v4.4.9", out)
        self.assertNotIn('src="http', out)  # no external scripts/images
        self.assertNotIn("cdn.jsdelivr", out)
        self.assertNotIn("googleapis", out)

    def test_dracula_palette_and_nerd_font(self):
        out = self.render()
        self.assertIn("#282a36", out)  # dracula background
        self.assertIn("#bd93f9", out)  # dracula purple
        self.assertIn("#8be9fd", out)  # dracula cyan
        self.assertIn("JetBrainsMono NF", out)
        self.assertIn("/font-regular.ttf", out)  # vendored font route

    def test_terminal_structure_present(self):
        out = self.render()
        self.assertIn('class="statusline"', out)
        self.assertIn('id="pane-cockpit"', out)
        self.assertIn('id="pane-appendix"', out)
        self.assertIn('id="pane-sec-1"', out)
        self.assertIn('id="pane-sources"', out)
        self.assertIn('class="statline"', out)
        self.assertIn("<details", out)  # vim folds
        self.assertIn('class="qf"', out)  # quickfix findings
        self.assertIn("What drives adoption of X?", out)
        self.assertNotIn('class="rail"', out)  # no left rail: scroll + statusline only

    def test_appendix_comes_after_prose_sections(self):
        out = self.render()
        self.assertLess(out.index('id="pane-sec-2"'), out.index('id="pane-appendix"'))

    def test_statusline_lists_all_destinations(self):
        out = self.render()
        for pid in ("pane-cockpit", "pane-appendix", "pane-sec-1", "pane-sec-2", "pane-sources"):
            self.assertIn(f'href="#{pid}"', out)

    def test_long_section_body_arrives_folded(self):
        self.data["sections"][0]["body"] = "long text. " * 120  # >700 chars
        out = self.render()
        fold_pos = out.index("pane-sec-1")
        fold = out[fold_pos:out.index("</details>", fold_pos)]
        self.assertNotIn("<details", fold.replace('<details class="fold"', "", 1))
        self.assertNotIn("<details open", out)

    def test_short_section_body_arrives_open(self):
        out = self.render()
        self.assertIn('<details class="fold" open>', out)

    def test_featured_chart_on_cockpit(self):
        out = self.render()
        cockpit_end = out.index('id="pane-sec-1"')
        cockpit = out[:cockpit_end]
        self.assertIn("// FEATURED", cockpit)
        self.assertIn("// BRIEF", cockpit)
        self.assertIn("// FINDINGS", cockpit)

    def test_small_bar_becomes_ranked_bars_not_canvas(self):
        # fixture: line(2 labels) + bar(3 labels, 1 series) -> bar is tuned to HTML bars
        out = self.render()
        self.assertIn('class="rb-row"', out)
        # only the featured line chart needs a canvas
        self.assertEqual(out.count("<canvas"), 1)

    def test_multi_series_bar_stays_canvas(self):
        self.data["charts"] = [{
            "type": "bar", "title": "Multi", "source": "[1]",
            "labels": ["a", "b", "c"],
            "series": [
                {"name": "s1", "values": [1, 2, 3]},
                {"name": "s2", "values": [3, 2, 1]},
            ],
        }]
        out = self.render()
        self.assertIn("<canvas", out)
        self.assertNotIn('class="rb-row"', out)

    def test_single_value_doughnut_becomes_ring_gauge(self):
        self.data["charts"] = [{
            "type": "doughnut", "title": "One", "source": "[1]",
            "labels": ["share of devs"], "series": [{"name": "s", "values": [13], "unit": "%"}],
        }]
        out = self.render()
        self.assertIn('class="gauge"', out)
        self.assertNotIn("<canvas", out)

    def test_insight_badge_rising_line(self):
        out = self.render()
        self.assertIn("+67%", out)  # fixture line: 3 -> 5 over 2024->2025
        self.assertIn("2024→2025", out)

    def test_insight_badge_falling_line(self):
        self.data["charts"] = [{
            "type": "line", "title": "Fall", "source": "[1]",
            "labels": ["2023", "2024"], "series": [{"name": "s", "values": [8, 2]}],
        }]
        out = self.render()
        self.assertIn("-75%", out)
        self.assertIn("ins down", out)

    def test_insight_badge_radar_strongest(self):
        self.data["charts"] = [{
            "type": "radar", "title": "R", "source": "[1]",
            "labels": ["speed", "safety", "tooling"],
            "series": [{"name": "s", "values": [3, 9, 5]}],
        }]
        out = self.render()
        self.assertIn("strongest: safety", out)

    def test_json_payload_embedded(self):
        out = self.render()
        self.assertIn("window.__DR__", out)

    def test_question_with_html_is_escaped(self):
        self.data["question"] = "<img src=x onerror=alert(1)>?"
        out = self.render()
        self.assertNotIn("<img src=x", out)

    def test_empty_charts_no_data_pane(self):
        self.data["charts"] = []
        out = self.render()
        self.assertNotIn('id="pane-data"', out)
        self.assertIn("no quantitative series", out)

    def test_hotlink_asset_when_no_local(self):
        self.data["assets"] = [{"url": "https://example.com/i.png", "caption": "cap"}]
        out = self.render()
        self.assertIn('src="https://example.com/i.png"', out)

    def test_local_asset_gets_capability_url(self):
        self.data["assets"] = [{"url": "https://example.com/i.png", "caption": "cap",
                                "local": "asset-1.png"}]
        out = self.render()
        self.assertIn('src="/reports/dr-test/assets/asset-1.png?k=KEY123"', out)
        self.assertIn("// IMAGERY", out)

    def test_many_sections_each_get_own_fold_and_nav_item(self):
        self.data["sections"] = [
            {"title": f"S{i}", "body": "b", "citations": [1]} for i in range(1, 9)
        ]
        out = self.render()
        for i in range(1, 9):
            self.assertIn(f'id="pane-sec-{i}"', out)
        self.assertEqual(out.count('<details class="fold"'), 8)

    def test_index_render(self):
        entries = [{
            "id": "dr-1", "question": "Q?", "status": "ready", "created": "2026-12-01T10:00:00Z",
            "duration_s": 100, "sources": 5, "charts": 2,
            "view_url": "http://198.51.100.7:8300/reports/dr-1?k=abc",
        }]
        out = report.render_index(entries)
        self.assertIn("dr-1", out)
        self.assertIn("OPEN REPORT", out)
        self.assertIn("DELETE", out)
        self.assertNotIn("<!--@", out)

    def test_index_empty_state(self):
        out = report.render_index([])
        self.assertIn("No research reports yet", out)
        self.assertNotIn('<article class="run-card', out)


# ------------------------------------------------------------ inline visuals


class InlineVisuals(unittest.TestCase):
    def setUp(self):
        self.data = valid_report()
        self.meta = {
            "id": "dr-test", "view_key": "KEY123",
            "stats": {"searches": 6, "pages": 4, "shell_calls": 7, "duration_s": 628.7},
        }

    def render(self):
        return report.render_report(self.data, self.meta)

    def test_chart_token_places_card_inside_section(self):
        self.data["sections"][0]["body"] += "\n{{chart:2}}\n"
        out = self.render()
        sec = out[out.index('id="pane-sec-1"'):out.index('id="pane-sec-2"')]
        self.assertIn('class="cc inline"', sec)
        self.assertIn('data-chart="1"', sec)  # charts[1] = the bar chart
        self.assertEqual(out.count('data-chart="1"'), 1)

    def test_all_placed_removes_appendix(self):
        self.data["sections"][0]["body"] += "\n{{chart:1}}\n{{chart:2}}\n"
        out = self.render()
        self.assertNotIn('id="pane-appendix"', out)
        self.assertNotIn('href="#pane-appendix"', out)
        self.assertNotIn("// DATA", out)
        self.assertIn("// FEATURED", out)  # cockpit highlight always present

    def test_featured_prefers_unplaced_chart(self):
        # charts[0] (line, 2 labels) and charts[1] (bar, 3 labels).
        self.data["sections"][0]["body"] += "\n{{chart:1}}\n"
        out = self.render()
        cockpit = out[:out.index('id="pane-sec-1"')]
        self.assertIn('data-chart="1"', cockpit)  # unplaced bar featured
        self.assertNotIn('data-chart="0"', cockpit)

    def test_unplaced_chart_lands_in_appendix(self):
        out = self.render()
        appendix = out[out.index('id="pane-appendix"'):out.index('id="pane-sources"')]
        self.assertIn("// DATA", appendix)
        self.assertIn('data-chart="1"', appendix)

    def test_inline_image_uses_mirrored_path(self):
        url = "https://example.com/i.png"
        self.data["assets"] = [{"url": url, "caption": "pic", "local": "asset-1.png"}]
        self.data["sections"][0]["body"] += f"\n![the pic]({url})\n"
        out = self.render()
        self.assertIn('class="fig"', out)
        self.assertIn('src="/reports/dr-test/assets/asset-1.png?k=KEY123"', out)
        self.assertIn("<figcaption>the pic</figcaption>", out)
        # placed inline: the asset must not be repeated in an appendix gallery
        self.assertNotIn("// IMAGERY", out)

    def test_inline_image_hotlink_fallback(self):
        url = "https://example.com/i.png"
        self.data["assets"] = [{"url": url, "caption": "pic"}]
        self.data["sections"][0]["body"] += f"\n![]({url})\n"
        out = self.render()
        self.assertIn(f'src="{url}"', out)
        fig = out[out.index('class="fig"'):out.index("// SOURCES")]
        self.assertNotIn("onerror", fig)

    def test_image_without_caption_has_no_figcaption(self):
        html_out = report.md_html("![](https://example.com/i.png)")
        self.assertIn('class="fig"', html_out)
        self.assertNotIn("<figcaption>", html_out)


# ------------------------------------------------------------- repair driver


class FakeOut:
    """Line iterator over FakeProc.lines; ends when the proc is closed."""

    def __init__(self, proc):
        self.proc = proc
        self.i = 0

    def __iter__(self):
        return self

    def __next__(self):
        while True:
            if self.i < len(self.proc.lines):
                line = self.proc.lines[self.i]
                self.i += 1
                return line
            if self.proc.closed:
                raise StopIteration
            time.sleep(0.002)


class FakeStdin:
    def __init__(self, proc):
        self.proc = proc
        self.closed = False

    def write(self, s):
        if self.closed:
            raise ValueError("closed")
        self.proc.written.append(s)
        self.proc.on_repair()

    def flush(self):
        pass

    def close(self):
        self.closed = True


class FakeProc:
    def __init__(self, on_repair=None):
        self.lines = []
        self.written = []
        self.on_repair = on_repair or (lambda: None)
        self.closed = False
        self.returncode = 0
        self.stdout = FakeOut(self)
        self.stderr = io.StringIO("")
        self.stdin = FakeStdin(self)

    def push(self, payload):
        self.lines.append(json.dumps(payload) + "\n")

    def push_raw(self, line):
        self.lines.append(line)

    def wait(self, timeout=None):
        self.closed = True
        return self.returncode

    def kill(self):
        self.closed = True


class RepairDriver(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.run_dir = Path(self._tmp.name)
        self.report_path = self.run_dir / "report.json"
        self._orig_spawn = app._spawn_runner
        app._spawn_runner = lambda question, run_dir, deadline: self.proc
        self.addCleanup(setattr, app, "_spawn_runner", self._orig_spawn)

    def spawn(self, proc):
        self.proc = proc
        return proc

    def write_report(self, data):
        self.report_path.write_text(json.dumps(data), encoding="utf-8")

    def drive(self, **kw):
        kw.setdefault("deadline_seconds", 5)
        return app.drive_research("q?", self.run_dir, **kw)

    def test_valid_first_turn_no_repair(self):
        self.write_report(valid_report())
        proc = FakeProc()
        proc.push({"ok": True, "searches": 1, "pages": 1, "shell_calls": 0})
        self.spawn(proc)
        outcome = self.drive()
        self.assertEqual(outcome["repairs"], 0)
        self.assertEqual(proc.written, [])
        self.assertTrue(proc.stdin.closed)

    def test_repair_round_fixes_report(self):
        broken = valid_report()
        broken["sections"][0]["body"] = "dangling [9]."
        self.write_report(broken)

        def on_repair():
            self.write_report(valid_report())
            proc.push({"ok": True})

        proc = FakeProc(on_repair)
        proc.push({"ok": True})
        self.spawn(proc)
        outcome = self.drive()
        self.assertEqual(outcome["repairs"], 1)
        self.assertEqual(len(proc.written), 1)
        self.assertIn("failed validation", proc.written[0])
        self.assertIn("no matching source", proc.written[0])

    def test_repairs_exhausted_raises_validation(self):
        broken = valid_report()
        broken["sections"][0]["body"] = "dangling [9]."
        self.write_report(broken)
        proc = FakeProc(lambda: proc.push({"ok": True}))
        proc.push({"ok": True})
        self.spawn(proc)
        with self.assertRaises(app.ResearchError) as ctx:
            self.drive(max_repairs=2)
        self.assertEqual(ctx.exception.kind, "validation")
        self.assertTrue(ctx.exception.errors)
        self.assertEqual(len(proc.written), 2)

    def test_failed_turn_raises_agent(self):
        proc = FakeProc()
        proc.push({"ok": False, "error": "agent run did not complete"})
        self.spawn(proc)
        with self.assertRaises(app.ResearchError) as ctx:
            self.drive()
        self.assertEqual(ctx.exception.kind, "agent")

    def test_unparseable_summary_raises(self):
        proc = FakeProc()
        proc.push_raw("this is not json\n")
        self.spawn(proc)
        with self.assertRaises(app.ResearchError) as ctx:
            self.drive()
        self.assertEqual(ctx.exception.kind, "agent")

    def test_eof_before_finish_raises(self):
        proc = FakeProc()
        proc.closed = True
        self.spawn(proc)
        with self.assertRaises(app.ResearchError) as ctx:
            self.drive()
        self.assertEqual(ctx.exception.kind, "agent")
        self.assertIn("exited before finishing", str(ctx.exception))

    def test_missing_report_repair_writes_it(self):
        def on_repair():
            self.write_report(valid_report())
            proc.push({"ok": True})

        proc = FakeProc(on_repair)
        proc.push({"ok": True})
        self.spawn(proc)
        outcome = self.drive()
        self.assertEqual(outcome["repairs"], 1)

    def test_nonzero_exit_after_valid_report_raises(self):
        self.write_report(valid_report())
        proc = FakeProc()
        proc.push({"ok": True})
        proc.returncode = 3
        self.spawn(proc)
        with self.assertRaises(app.ResearchError) as ctx:
            self.drive()
        self.assertEqual(ctx.exception.kind, "agent")
        self.assertIn("exited 3", str(ctx.exception))

    def test_deadline_exceeded(self):
        original_grace = app._GRACE_SECONDS
        app._GRACE_SECONDS = 0.05
        self.addCleanup(setattr, app, "_GRACE_SECONDS", original_grace)
        proc = FakeProc()  # never prints, never closes
        self.spawn(proc)
        try:
            with self.assertRaises(app.ResearchError) as ctx:
                self.drive(deadline_seconds=0.02)
            self.assertEqual(ctx.exception.kind, "deadline")
        finally:
            proc.closed = True


# ------------------------------------------------------------ assets + mirror


class AssetMirror(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.run_dir = Path(self._tmp.name)
        self._orig_allowed = app._target_allowed
        self.addCleanup(setattr, app, "_target_allowed", self._orig_allowed)

    def _allow_all(self):
        app._target_allowed = lambda url: True

    def test_mirror_writes_local(self):
        self._patch_fetch(b"\x89PNG-fake", "image/png")
        self._allow_all()
        data = {"assets": [{"url": "https://example.com/i.png", "caption": "c"}]}
        app.mirror_assets(self.run_dir, data)
        self.assertEqual(data["assets"][0]["local"], "asset-1.png")
        self.assertTrue((self.run_dir / "assets" / "asset-1.png").exists())

    def test_oversized_asset_hotlinks(self):
        self._patch_fetch(b"x" * (app.MAX_ASSET_BYTES + 1), "image/png")
        self._allow_all()
        data = {"assets": [{"url": "https://example.com/i.png", "caption": "c"}]}
        app.mirror_assets(self.run_dir, data)
        self.assertNotIn("local", data["assets"][0])

    def test_non_image_hotlinks(self):
        self._patch_fetch(b"<html>", "text/html")
        self._allow_all()
        data = {"assets": [{"url": "https://example.com/i.png", "caption": "c"}]}
        app.mirror_assets(self.run_dir, data)
        self.assertNotIn("local", data["assets"][0])

    def test_fetch_failure_hotlinks(self):
        def broken(url, *, timeout):
            raise OSError("nope")

        original = app._fetch_bytes
        app._fetch_bytes = broken
        self.addCleanup(setattr, app, "_fetch_bytes", original)
        self._allow_all()
        data = {"assets": [{"url": "https://example.com/i.png", "caption": "c"}]}
        app.mirror_assets(self.run_dir, data)
        self.assertNotIn("local", data["assets"][0])

    def test_ssrf_denied_target_hotlinks(self):
        app._target_allowed = lambda url: False
        called = []

        def spy(url, *, timeout):
            called.append(url)
            return b"x", "image/png"

        original_fetch = app._fetch_bytes
        app._fetch_bytes = spy
        self.addCleanup(setattr, app, "_fetch_bytes", original_fetch)
        data = {"assets": [{"url": "http://192.168.100.100:4000/x", "caption": "c"}]}
        app.mirror_assets(self.run_dir, data)
        self.assertEqual(called, [])
        self.assertNotIn("local", data["assets"][0])

    def _patch_fetch(self, blob, ctype):
        def fake(url, *, timeout):
            return blob, ctype

        original = app._fetch_bytes
        app._fetch_bytes = fake
        self.addCleanup(setattr, app, "_fetch_bytes", original)


class TargetAllowed(unittest.TestCase):
    def test_public_ip_allowed(self):
        original = app.socket.getaddrinfo
        app.socket.getaddrinfo = lambda host, port: [(2, 1, 6, "", ("93.184.216.34", 0))]
        self.addCleanup(setattr, app.socket, "getaddrinfo", original)
        self.assertTrue(app._target_allowed("https://example.com/x"))

    def test_private_ip_denied(self):
        original = app.socket.getaddrinfo
        app.socket.getaddrinfo = lambda host, port: [(2, 1, 6, "", ("192.168.100.100", 0))]
        self.addCleanup(setattr, app.socket, "getaddrinfo", original)
        self.assertFalse(app._target_allowed("http://192.168.100.100:4000/x"))

    def test_loopback_denied(self):
        original = app.socket.getaddrinfo
        app.socket.getaddrinfo = lambda host, port: [(2, 1, 6, "", ("127.0.0.1", 0))]
        self.addCleanup(setattr, app.socket, "getaddrinfo", original)
        self.assertFalse(app._target_allowed("http://127.0.0.1:8300/"))

    def test_bad_scheme_denied(self):
        self.assertFalse(app._target_allowed("ftp://example.com/x"))

    def test_dns_failure_denied(self):
        original = app.socket.getaddrinfo
        app.socket.getaddrinfo = lambda host, port: (_ for _ in ()).throw(OSError("dns"))
        self.addCleanup(setattr, app.socket, "getaddrinfo", original)
        _set_proxy_env(self)  # direct fetch: DNS failure stays fatal
        self.assertFalse(app._target_allowed("https://nope.invalid/x"))

    def test_dns_failure_allowed_via_egress_proxy(self):
        # Sandboxed deployment: no external DNS, fetch routed through the
        # egress proxy which resolves and enforces public-only server side.
        original = app.socket.getaddrinfo
        app.socket.getaddrinfo = lambda host, port: (_ for _ in ()).throw(OSError("dns"))
        self.addCleanup(setattr, app.socket, "getaddrinfo", original)
        _set_proxy_env(self, HTTPS_PROXY="http://egress-proxy:3128")
        self.assertTrue(app._target_allowed("https://www.example.com/img.png"))

    def test_dns_failure_with_noproxy_host_denied(self):
        original = app.socket.getaddrinfo
        app.socket.getaddrinfo = lambda host, port: (_ for _ in ()).throw(OSError("dns"))
        self.addCleanup(setattr, app.socket, "getaddrinfo", original)
        _set_proxy_env(self, HTTPS_PROXY="http://egress-proxy:3128",
                       NO_PROXY="example.com")
        self.assertFalse(app._target_allowed("https://cdn.example.com/img.png"))

    def test_private_ip_still_denied_with_proxy(self):
        # Local DNS works and resolves private: the local guard stays
        # authoritative even when a proxy is configured.
        original = app.socket.getaddrinfo
        app.socket.getaddrinfo = lambda host, port: [(2, 1, 6, "", ("192.168.100.100", 0))]
        self.addCleanup(setattr, app.socket, "getaddrinfo", original)
        _set_proxy_env(self, HTTPS_PROXY="http://egress-proxy:3128")
        self.assertFalse(app._target_allowed("https://192.168.100.100:4000/x"))


class MirrorProxyHelper(unittest.TestCase):
    def test_https_uses_https_proxy(self):
        _set_proxy_env(self, HTTPS_PROXY="http://p:3128")
        self.assertEqual(app._mirror_proxy_for("https://example.com/i.png"),
                         "http://p:3128")

    def test_lowercase_env_and_fallback(self):
        _set_proxy_env(self, https_proxy="http://p:3129")
        self.assertEqual(app._mirror_proxy_for("https://example.com/i.png"),
                         "http://p:3129")

    def test_http_scheme_uses_http_proxy(self):
        _set_proxy_env(self, HTTP_PROXY="http://p:3130", HTTPS_PROXY="http://p:3128")
        self.assertEqual(app._mirror_proxy_for("http://example.com/i.png"),
                         "http://p:3130")

    def test_noproxy_suffix_bypasses(self):
        _set_proxy_env(self, HTTPS_PROXY="http://p:3128", NO_PROXY="localhost,.internal")
        self.assertIsNone(app._mirror_proxy_for("https://api.internal:443/i.png"))

    def test_noproxy_exact_host_bypasses(self):
        _set_proxy_env(self, HTTPS_PROXY="http://p:3128", no_proxy="localhost,127.0.0.1")
        self.assertIsNone(app._mirror_proxy_for("https://localhost:8300/x"))

    def test_no_env_means_direct(self):
        _set_proxy_env(self)
        self.assertIsNone(app._mirror_proxy_for("https://example.com/i.png"))


# ------------------------------------------------------------- storage / TTL


class StorageTTL(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig_state = app.STATE_DIR
        app.STATE_DIR = Path(self._tmp.name) / "reports"
        app.STATE_DIR.mkdir(parents=True)
        self.addCleanup(setattr, app, "STATE_DIR", self._orig_state)

    def _seed(self, rid, status="ready", age=0.0, created="2026-12-01T00:00:00Z"):
        run_dir = app.STATE_DIR / rid
        run_dir.mkdir(parents=True, exist_ok=True)
        meta = {"id": rid, "question": "q?", "status": status,
                "created": created, "view_key": "k-" + rid}
        app._write_meta(run_dir, meta)
        if age:
            old = time.time() - age
            os.utime(run_dir / "meta.json", (old, old))
        return run_dir

    def test_list_runs_sorted_desc(self):
        self._seed("dr-1", created="2026-12-01T00:00:00Z")
        self._seed("dr-2", created="2026-12-02T00:00:00Z")
        ids = [m["id"] for m in app._list_runs()]
        self.assertEqual(ids, ["dr-2", "dr-1"])

    def test_ttl_sweep_removes_old_runs(self):
        self._seed("dr-old", age=app.DR_TTL_DAYS * 86400 + 100)
        self._seed("dr-new", age=10)
        removed = app.sweep_ttl()
        self.assertEqual(removed, 1)
        self.assertFalse((app.STATE_DIR / "dr-old").exists())
        self.assertTrue((app.STATE_DIR / "dr-new").exists())

    def test_ttl_sweep_keeps_running_orphans(self):
        self._seed("dr-orphan", status="running", age=app.DR_TTL_DAYS * 86400 + 100)
        removed = app.sweep_ttl()
        self.assertEqual(removed, 0)
        self.assertTrue((app.STATE_DIR / "dr-orphan").exists())


class RunnerEnvProxy(unittest.TestCase):
    """DR_PROXY + DR_PROXY_KEEP_LAN_DIRECT knob."""

    KEYS = ("DR_PROXY", "DR_PROXY_KEEP_LAN_DIRECT", "DR_PROXY_LAN_HOSTS", "NO_PROXY")

    def _patch_env(self, **items):
        saved = {k: os.environ.get(k) for k in self.KEYS}
        for key in self.KEYS:
            os.environ.pop(key, None)
        os.environ.update(items)

        def restore():
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        self.addCleanup(restore)

    def test_no_proxy_untouched_without_dr_proxy(self):
        self._patch_env()
        env = app._runner_env()
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertNotIn("HTTP_PROXY", env)

    def test_proxy_set_without_lan_hosts_keeps_only_loopback_direct(self):
        self._patch_env(DR_PROXY="http://egress-proxy:3128")
        env = app._runner_env()
        self.assertEqual(env["HTTPS_PROXY"], "http://egress-proxy:3128")
        self.assertEqual(env["HTTP_PROXY"], "http://egress-proxy:3128")
        self.assertIn("localhost", env["NO_PROXY"])
        self.assertNotIn("192.168.100.100", env["NO_PROXY"])

    def test_proxy_lan_hosts_bypass_proxy_by_default(self):
        self._patch_env(DR_PROXY="http://egress-proxy:3128",
                        DR_PROXY_LAN_HOSTS="192.168.100.100, example.local ,")
        env = app._runner_env()
        self.assertEqual(env["HTTP_PROXY"], "http://egress-proxy:3128")
        self.assertIn("192.168.100.100", env["NO_PROXY"])
        self.assertIn("example.local", env["NO_PROXY"])
        self.assertIn("localhost", env["NO_PROXY"])

    def test_keep_lan_direct_false_routes_litellm_through_proxy(self):
        self._patch_env(DR_PROXY="http://egress-proxy:3128",
                        DR_PROXY_LAN_HOSTS="192.168.100.100",
                        DR_PROXY_KEEP_LAN_DIRECT="false")
        env = app._runner_env()
        self.assertEqual(env["HTTP_PROXY"], "http://egress-proxy:3128")
        self.assertNotIn("192.168.100.100", env["NO_PROXY"])
        self.assertIn("localhost", env["NO_PROXY"])


# ------------------------------------------------------------- HTTP layer


class HTTPIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = None

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._orig = {
            "token": app.RESEARCH_TOKEN,
            "expected": app._EXPECTED_AUTHORIZATION,
            "state": app.STATE_DIR,
            "public_base": app.DR_PUBLIC_BASE,
        }
        app.RESEARCH_TOKEN = "integration-token"
        app._EXPECTED_AUTHORIZATION = b"Bearer integration-token"
        app.STATE_DIR = Path(self._tmp.name) / "reports"
        app.DR_PUBLIC_BASE = "http://198.51.100.7:8300"
        app.STATE_DIR.mkdir(parents=True)
        self.addCleanup(self._restore)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _restore(self):
        app.RESEARCH_TOKEN = self._orig["token"]
        app._EXPECTED_AUTHORIZATION = self._orig["expected"]
        app.STATE_DIR = self._orig["state"]
        app.DR_PUBLIC_BASE = self._orig["public_base"]

    def _request(self, method, path, body=None, headers=None):
        request_headers = {"Content-Type": "application/json"}
        request_headers.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=request_headers)
            response = conn.getresponse()
            raw = response.read()
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = raw.decode("utf-8", "replace")
            return response.status, parsed
        finally:
            conn.close()

    def _auth(self, token="integration-token"):
        return {"Authorization": f"Bearer {token}"}

    def _seed_run(self, rid="dr-seed", status="ready", with_html=True, with_asset=False):
        run_dir = app.STATE_DIR / rid
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "meta.json").write_text(json.dumps({
            "id": rid, "question": "Seeded question?", "status": status,
            "created": "2026-12-01T10:00:00Z", "view_key": "k123",
            "duration_s": 42.0, "sources": 3, "charts": 1,
            "stats": {"searches": 2, "pages": 1, "shell_calls": 0, "duration_s": 42.0},
        }))
        if with_html:
            (run_dir / "report.html").write_text("<html>seed report</html>")
        if with_asset:
            (run_dir / "assets").mkdir(exist_ok=True)
            (run_dir / "assets" / "asset-1.png").write_bytes(b"\x89PNG")
        return run_dir

    # health
    def test_health(self):
        status, body = self._request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "ok", "backend": "opencode-runner"})

    # research
    def test_research_requires_token(self):
        status, _ = self._request("POST", "/research", json.dumps({"question": "q"}).encode())
        self.assertEqual(status, 401)
        status, _ = self._request("POST", "/research", json.dumps({"question": "q"}).encode(),
                                  self._auth("wrong"))
        self.assertEqual(status, 401)

    def test_research_missing_question(self):
        status, body = self._request("POST", "/research", b"{}", self._auth())
        self.assertEqual(status, 400)
        self.assertIn("question", body["error"])

    def test_research_success_shape(self):
        original = app.do_research
        app.do_research = lambda q: {
            "report_id": "dr-1", "html_url": "http://x/reports/dr-1?k=k",
            "markdown": "# md", "sources": 3, "charts": 1, "repairs": 0,
            "stats": {"searches": 1, "pages": 1, "shell_calls": 0, "duration_s": 1.0},
        }
        self.addCleanup(setattr, app, "do_research", original)
        status, body = self._request("POST", "/research", json.dumps({"question": "q"}).encode(),
                                     self._auth())
        self.assertEqual(status, 200)
        self.assertEqual(body["report_id"], "dr-1")
        self.assertEqual(body["markdown"], "# md")

    def test_research_busy_is_503(self):
        original = app.do_research
        def busy(q):
            raise app.ResearchError("another research is already running", kind="busy")
        app.do_research = busy
        self.addCleanup(setattr, app, "do_research", original)
        status, body = self._request("POST", "/research", json.dumps({"question": "q"}).encode(),
                                     self._auth())
        self.assertEqual(status, 503)

    def test_research_validation_failure_is_502_with_errors(self):
        original = app.do_research
        def invalid(q):
            raise app.ResearchError("still invalid", kind="validation", errors=["err one"])
        app.do_research = invalid
        self.addCleanup(setattr, app, "do_research", original)
        status, body = self._request("POST", "/research", json.dumps({"question": "q"}).encode(),
                                     self._auth())
        self.assertEqual(status, 502)
        self.assertEqual(body["errors"], ["err one"])

    def test_invalid_json_is_400(self):
        status, _ = self._request("POST", "/research", b"not json", self._auth())
        self.assertEqual(status, 400)

    # reports
    def test_index_requires_auth(self):
        self._seed_run()
        status, _ = self._request("GET", "/reports/")
        self.assertEqual(status, 401)
        status, _ = self._request("GET", "/reports?k=not-a-key")
        self.assertEqual(status, 401)

    def test_index_lists_runs_with_token(self):
        self._seed_run()
        status, body = self._request("GET", "/reports/", headers=self._auth())
        self.assertEqual(status, 200)
        self.assertIn("Seeded question?", body)
        self.assertIn("dr-seed", body)
        self.assertIn("OPEN REPORT", body)

    def test_index_accepts_valid_view_key(self):
        self._seed_run()
        status, body = self._request("GET", "/reports?k=k123")
        self.assertEqual(status, 200)
        self.assertIn("dr-seed", body)

    def test_report_requires_capability_key(self):
        self._seed_run()
        status, _ = self._request("GET", "/reports/dr-seed")
        self.assertEqual(status, 404)
        status, _ = self._request("GET", "/reports/dr-seed?k=wrong")
        self.assertEqual(status, 404)
        status, body = self._request("GET", "/reports/dr-seed?k=k123")
        self.assertEqual(status, 200)
        self.assertIn("seed report", body)
        status, body = self._request("GET", "/reports/dr-seed/?k=k123")
        self.assertEqual(status, 200)

    def test_unknown_report_is_404(self):
        status, _ = self._request("GET", "/reports/dr-nope?k=k123")
        self.assertEqual(status, 404)

    def test_failed_run_has_no_report(self):
        self._seed_run(rid="dr-fail", status="failed", with_html=False)
        status, body = self._request("GET", "/reports/dr-fail?k=k123")
        self.assertEqual(status, 404)

    def test_asset_serving(self):
        self._seed_run(with_asset=True)
        status, body = self._request("GET", "/reports/dr-seed/assets/asset-1.png?k=k123")
        self.assertEqual(status, 200)
        self.assertIn("PNG", body)  # decode fallback keeps ASCII intact

    def test_asset_name_traversal_blocked(self):
        self._seed_run(with_asset=True)
        status, _ = self._request("GET", "/reports/dr-seed/assets/..%2Fmeta.json?k=k123")
        self.assertEqual(status, 404)
        status, _ = self._request("GET", "/reports/dr-seed/assets/asset-1.png?k=wrong")
        self.assertEqual(status, 404)

    def test_delete_requires_token(self):
        self._seed_run()
        status, _ = self._request("DELETE", "/reports/dr-seed")
        self.assertEqual(status, 401)
        status, _ = self._request("DELETE", "/reports/dr-seed", None, self._auth("wrong"))
        self.assertEqual(status, 401)

    def test_delete_removes_run(self):
        self._seed_run()
        status, body = self._request("DELETE", "/reports/dr-seed", None, self._auth())
        self.assertEqual(status, 204)
        self.assertFalse((app.STATE_DIR / "dr-seed").exists())
        status, _ = self._request("GET", "/reports/dr-seed?k=k123")
        self.assertEqual(status, 404)

    def test_delete_unknown_is_404(self):
        status, _ = self._request("DELETE", "/reports/dr-nope", None, self._auth())
        self.assertEqual(status, 404)

    def test_question_too_long_is_400(self):
        status, _ = self._request("POST", "/research",
                                  json.dumps({"question": "x" * (app.QUESTION_MAX + 1)}).encode(),
                                  self._auth())
        self.assertEqual(status, 400)

    def test_font_served_keyless(self):
        status, body = self._request("GET", "/font-regular.ttf")
        self.assertEqual(status, 200)
        self.assertTrue(len(body.encode("utf-8")) > 1000)
        status, _ = self._request("GET", "/font-bold.ttf")
        self.assertEqual(status, 200)
        status, _ = self._request("GET", "/font-italic.ttf")
        self.assertEqual(status, 404)


# ------------------------------------------------------------- startup checks


class StartupChecks(unittest.TestCase):
    def test_missing_token_reported(self):
        original = app.RESEARCH_TOKEN
        app.RESEARCH_TOKEN = ""
        self.addCleanup(setattr, app, "RESEARCH_TOKEN", original)
        missing = app._startup_missing()
        self.assertTrue(any("DR_TOKEN" in m for m in missing))

    def test_missing_bun_reported(self):
        original = app.DR_BUN
        app.DR_BUN = "/nonexistent/bun"
        self.addCleanup(setattr, app, "DR_BUN", original)
        missing = app._startup_missing()
        self.assertTrue(any("DR_BUN" in m for m in missing))

    def test_missing_runner_reported(self):
        original = app.RUNNER_DIR
        app.RUNNER_DIR = original / "does-not-exist"
        self.addCleanup(setattr, app, "RUNNER_DIR", original)
        missing = app._startup_missing()
        self.assertTrue(any("run.ts" in m for m in missing))

    def test_missing_template_reported(self):
        original = report.TEMPLATE_DIR
        report.TEMPLATE_DIR = original / "nope"
        self.addCleanup(setattr, report, "TEMPLATE_DIR", original)
        missing = app._startup_missing()
        self.assertTrue(any("templates/" in m for m in missing))

    def test_missing_vendor_reported(self):
        original = report.VENDOR_CHART_JS
        report.VENDOR_CHART_JS = original.parent / "nope.js"
        self.addCleanup(setattr, report, "VENDOR_CHART_JS", original)
        missing = app._startup_missing()
        self.assertTrue(any("chart.umd.js" in m for m in missing))


class ModelIdLabel(unittest.TestCase):
    def test_model_id_follows_the_runner_config(self):
        cfg = json.loads(
            (app.BASE_DIR / "runner" / "opencode.json").read_text(encoding="utf-8"))
        expected = cfg["agents"][cfg["default_agent"]]["model"].split("/", 1)[-1]
        self.assertEqual(app.MODEL_ID, expected)
        self.assertNotEqual(app.MODEL_ID, "unknown")


if __name__ == "__main__":
    unittest.main(verbosity=2)
