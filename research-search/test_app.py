"""Offline unit tests for the runner-backed research-search service.

Runs on the host with stdlib unittest only; run_runner is monkeypatched, so
no real subprocess is spawned: python3 test_app.py
"""

import http.client
import json
import os
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import app  # noqa: E402


def _search_payload(results, provider="tavily"):
    return {
        "ok": True,
        "mode": "search",
        "target": "q",
        "provider": provider,
        "results": results,
        "boot_ms": 60,
        "tool_ms": 100,
        "total_ms": 200,
    }


def _result(url="https://example.com/a", title="Example A", content="snippet text"):
    return {"url": url, "title": title, "content": content}


def _fetch_payload(url="https://example.com/", content="page text", truncated=False):
    return {
        "ok": True,
        "mode": "fetch",
        "target": url,
        "content": content,
        "content_type": "text/html; charset=utf-8",
        "truncated": truncated,
        "bytes": len(content),
        "boot_ms": 60,
        "tool_ms": 100,
        "total_ms": 200,
    }


class RunnerSeamMixin:
    """Install a fake run_runner for the duration of a test."""

    def patch_runner(self, fn):
        original = app.run_runner
        app.run_runner = fn
        self.addCleanup(setattr, app, "run_runner", original)


class SearchFlow(RunnerSeamMixin, unittest.TestCase):
    def test_mapping_and_order(self):
        payload = _search_payload([
            _result("https://a.example/", "A", "aaa"),
            _result("https://b.example/", "B", "bbb"),
        ])
        self.patch_runner(lambda args, *, timeout: payload)
        items = app.search_results("q", 8)
        self.assertEqual([i["link"] for i in items], ["https://a.example/", "https://b.example/"])
        self.assertEqual(items[0], {"link": "https://a.example/", "title": "A", "snippet": "aaa"})

    def test_title_falls_back_to_url_when_empty(self):
        payload = _search_payload([{"url": "https://a.example/", "title": "", "content": "x"}])
        self.patch_runner(lambda args, *, timeout: payload)
        items = app.search_results("q", 8)
        self.assertEqual(items[0]["title"], "https://a.example/")

    def test_title_is_stripped(self):
        payload = _search_payload([{"url": "https://a.example/", "title": "  Padded  ", "content": "x"}])
        self.patch_runner(lambda args, *, timeout: payload)
        items = app.search_results("q", 8)
        self.assertEqual(items[0]["title"], "Padded")

    def test_snippet_entry_cap(self):
        content = "x" * (app.SNIPPET_ENTRY_MAX + 100)
        payload = _search_payload([_result(content=content)])
        self.patch_runner(lambda args, *, timeout: payload)
        items = app.search_results("q", 8)
        self.assertEqual(len(items[0]["snippet"]), app.SNIPPET_ENTRY_MAX)

    def test_snippet_absolute_cap(self):
        original = app.SNIPPET_MAX
        app.SNIPPET_MAX = 100
        self.addCleanup(setattr, app, "SNIPPET_MAX", original)
        content = "y" * 600  # passes the 500 entry cap, hits the 100 absolute cap
        payload = _search_payload([_result(content=content)])
        self.patch_runner(lambda args, *, timeout: payload)
        items = app.search_results("q", 8)
        self.assertEqual(items[0]["snippet"], "y" * 100)

    def test_count_clamped_to_max_and_forwarded(self):
        seen = {}

        def fake(args, *, timeout):
            seen["args"] = args
            return _search_payload([_result()])

        self.patch_runner(fake)
        app.search_results("q", 999)
        self.assertIn("--count", seen["args"])
        count_value = seen["args"][seen["args"].index("--count") + 1]
        self.assertEqual(count_value, str(app.MAX_COUNT))

    def test_runner_args_shape(self):
        seen = {}

        def fake(args, *, timeout):
            seen["args"] = args
            seen["timeout"] = timeout
            return _search_payload([_result()])

        self.patch_runner(fake)
        app.search_results("hello world", 5)
        self.assertEqual(
            seen["args"],
            ["--mode", "search", "--query", "hello world", "--count", "5"],
        )
        self.assertEqual(seen["timeout"], app.SCOUT_DEADLINE)

    def test_empty_results_raises_no_results(self):
        self.patch_runner(lambda args, *, timeout: _search_payload([]))
        with self.assertRaises(app.RunnerError) as ctx:
            app.search_results("q", 8)
        self.assertEqual(ctx.exception.error, "no_results")

    def test_semaphore_overload_raises_overloaded(self):
        for _ in range(app.SCOUT_MAX_CONCURRENT):
            self.assertTrue(app._SEMAPHORE.acquire(blocking=False))
        self.addCleanup(lambda: [app._SEMAPHORE.release() for _ in range(app.SCOUT_MAX_CONCURRENT)])
        original_wait = app.SEM_WAIT_SECONDS
        app.SEM_WAIT_SECONDS = 0.01
        self.addCleanup(setattr, app, "SEM_WAIT_SECONDS", original_wait)

        def fake(args, *, timeout):
            raise AssertionError("runner must not be invoked when the semaphore is full")

        self.patch_runner(fake)
        with self.assertRaises(app.RunnerError) as ctx:
            app.search_results("q", 8)
        self.assertEqual(ctx.exception.error, "overloaded")


class FetchFlow(RunnerSeamMixin, unittest.TestCase):
    def test_fetch_mapping(self):
        payload = _fetch_payload("https://example.com/", "hello page", truncated=True)
        self.patch_runner(lambda args, *, timeout: payload)
        docs = app.fetch_urls(["https://example.com/"])
        self.assertEqual(len(docs), 1)
        doc = docs[0]
        self.assertEqual(doc["page_content"], "hello page")
        self.assertEqual(
            doc["metadata"],
            {
                "source": "https://example.com/",
                "url": "https://example.com/",
                "title": "",
                "truncated": True,
                "fetch_mode": "agent_page",
            },
        )

    def test_fetch_args_shape(self):
        seen = {}

        def fake(args, *, timeout):
            seen["args"] = args
            return _fetch_payload()

        self.patch_runner(fake)
        app.fetch_urls(["https://example.com/"])
        self.assertEqual(seen["args"], ["--mode", "fetch", "--url", "https://example.com/"])

    def test_url_forbidden_fails_the_url(self):
        def fake(args, *, timeout):
            raise app.RunnerError("url_forbidden", exit_code=2, error="url_forbidden")

        self.patch_runner(fake)
        self.assertEqual(app.fetch_urls(["http://192.168.100.100:4000/v1/models"]), [])

    def test_mixed_success_and_failure(self):
        def fake(args, *, timeout):
            url = args[args.index("--url") + 1]
            if "bad" in url:
                raise app.RunnerError("tool_failed", exit_code=3, error="tool_failed")
            return _fetch_payload(url, "ok page")

        self.patch_runner(fake)
        docs = app.fetch_urls(["https://good.example/", "https://bad.example/"])
        self.assertEqual(len(docs), 1)
        self.assertEqual(docs[0]["metadata"]["url"], "https://good.example/")

    def test_semaphore_wait_timeout_fails_the_url(self):
        for _ in range(app.SCOUT_MAX_CONCURRENT):
            self.assertTrue(app._SEMAPHORE.acquire(blocking=False))
        self.addCleanup(lambda: [app._SEMAPHORE.release() for _ in range(app.SCOUT_MAX_CONCURRENT)])
        original_wait = app.SEM_WAIT_SECONDS
        app.SEM_WAIT_SECONDS = 0.01
        self.addCleanup(setattr, app, "SEM_WAIT_SECONDS", original_wait)

        def fake(args, *, timeout):
            raise AssertionError("runner must not be invoked when the semaphore is full")

        self.patch_runner(fake)
        self.assertEqual(app.fetch_urls(["https://example.com/"]), [])


class HTTPIntegration(RunnerSeamMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.server.shutdown()
        finally:
            cls.server.server_close()
            cls.thread.join(timeout=2)

    def setUp(self):
        self.original_token = app.RESEARCH_TOKEN
        self.original_authorization = app._EXPECTED_AUTHORIZATION
        app.RESEARCH_TOKEN = "integration-test-token"
        app._EXPECTED_AUTHORIZATION = b"Bearer integration-test-token"
        self.addCleanup(setattr, app, "RESEARCH_TOKEN", self.original_token)
        self.addCleanup(setattr, app, "_EXPECTED_AUTHORIZATION", self.original_authorization)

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
                parsed = raw
            return response.status, parsed
        finally:
            conn.close()

    def _post(self, body, *, path="/search", headers=None):
        base = {"Authorization": "Bearer integration-test-token"}
        base.update(headers or {})
        return self._request("POST", path, body=body, headers=base)

    # -- health ---------------------------------------------------------

    def test_health_shape(self):
        status, body = self._request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"status": "ok", "backend": "opencode-runner"})

    # -- auth -----------------------------------------------------------

    def test_missing_token_is_401(self):
        status, body = self._post(json.dumps({"query": "x"}).encode(), headers={"Authorization": ""})
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})

    def test_wrong_token_is_401(self):
        status, body = self._post(
            json.dumps({"query": "x"}).encode(),
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(body, {"error": "unauthorized"})

    # -- body validation --------------------------------------------------

    def test_invalid_json_is_400(self):
        status, body = self._post(b"not json")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_json")

    def test_non_dict_json_is_400(self):
        status, body = self._post(b"[]")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_json")

    def test_oversized_body_is_413(self):
        status, body = self._post(
            b"", headers={"Content-Length": str(app.MAX_BODY_BYTES + 1)}
        )
        self.assertEqual(status, 413)

    def test_missing_query_is_400(self):
        status, body = self._post(json.dumps({"count": 5}).encode())
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "missing 'query' string")

    def test_missing_urls_is_400(self):
        status, body = self._post(json.dumps({}).encode(), path="/fetch")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "missing 'urls' list")

    # -- search mapping over HTTP ------------------------------------------

    def test_search_success(self):
        payload = _search_payload([
            _result("https://a.example/", "A", "x" * 600),
            _result("https://b.example/", "B", "bbb"),
        ])
        self.patch_runner(lambda args, *, timeout: payload)
        status, body = self._post(json.dumps({"query": "test", "count": 5}).encode())
        self.assertEqual(status, 200)
        self.assertEqual(len(body), 2)
        self.assertEqual(body[0]["link"], "https://a.example/")
        self.assertEqual(body[0]["title"], "A")
        self.assertEqual(len(body[0]["snippet"]), app.SNIPPET_ENTRY_MAX)
        self.assertNotIn("published", body[0])

    def test_search_no_results_is_502_internal(self):
        def fake(args, *, timeout):
            raise app.RunnerError("no_results", exit_code=3, error="no_results")

        self.patch_runner(fake)
        status, body = self._post(json.dumps({"query": "test"}).encode())
        self.assertEqual(status, 502)
        self.assertEqual(body, {"error": "internal_error"})

    def test_search_exit_3_is_502_upstream(self):
        def fake(args, *, timeout):
            raise app.RunnerError("tool_failed", exit_code=3, error="tool_failed")

        self.patch_runner(fake)
        status, body = self._post(json.dumps({"query": "test"}).encode())
        self.assertEqual(status, 502)
        self.assertEqual(body, {"error": "upstream_error"})

    def test_search_exit_4_is_503(self):
        def fake(args, *, timeout):
            raise app.RunnerError("deadline", exit_code=4, error="deadline")

        self.patch_runner(fake)
        status, body = self._post(json.dumps({"query": "test"}).encode())
        self.assertEqual(status, 503)
        self.assertEqual(body, {"error": "overloaded"})

    def test_search_timeout_is_503(self):
        def fake(args, *, timeout):
            raise app.RunnerError("runner timed out", error="timeout")

        self.patch_runner(fake)
        status, body = self._post(json.dumps({"query": "test"}).encode())
        self.assertEqual(status, 503)
        self.assertEqual(body, {"error": "overloaded"})

    def test_search_other_runner_failure_is_502_internal(self):
        def fake(args, *, timeout):
            raise app.RunnerError("boom", exit_code=2, error="url_forbidden")

        self.patch_runner(fake)
        status, body = self._post(json.dumps({"query": "test"}).encode())
        self.assertEqual(status, 502)
        self.assertEqual(body, {"error": "internal_error"})

    def test_search_semaphore_overload_is_503(self):
        for _ in range(app.SCOUT_MAX_CONCURRENT):
            self.assertTrue(app._SEMAPHORE.acquire(blocking=False))
        self.addCleanup(lambda: [app._SEMAPHORE.release() for _ in range(app.SCOUT_MAX_CONCURRENT)])
        original_wait = app.SEM_WAIT_SECONDS
        app.SEM_WAIT_SECONDS = 0.01
        self.addCleanup(setattr, app, "SEM_WAIT_SECONDS", original_wait)
        status, body = self._post(json.dumps({"query": "test"}).encode())
        self.assertEqual(status, 503)
        self.assertEqual(body, {"error": "overloaded"})

    # -- fetch mapping over HTTP -------------------------------------------

    def test_fetch_success(self):
        def fake(args, *, timeout):
            return _fetch_payload("https://example.com/", "page body", truncated=False)

        self.patch_runner(fake)
        status, body = self._post(
            json.dumps({"urls": ["https://example.com/"]}).encode(), path="/fetch"
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(body), 1)
        self.assertEqual(body[0]["page_content"], "page body")
        self.assertEqual(body[0]["metadata"]["fetch_mode"], "agent_page")
        self.assertFalse(body[0]["metadata"]["truncated"])

    def test_fetch_all_urls_fail_is_502(self):
        def fake(args, *, timeout):
            raise app.RunnerError("url_forbidden", exit_code=2, error="url_forbidden")

        self.patch_runner(fake)
        status, body = self._post(
            json.dumps({"urls": ["http://localhost:8080/health"]}).encode(), path="/fetch"
        )
        self.assertEqual(status, 502)
        self.assertEqual(body["error"], "no content extracted")
        self.assertEqual(body["urls"], ["http://localhost:8080/health"])

    def test_fetch_dedups_and_caps_urls(self):
        seen = []

        def fake(args, *, timeout):
            url = args[args.index("--url") + 1]
            seen.append(url)
            return _fetch_payload(url, "ok")

        self.patch_runner(fake)
        urls = ["https://a.example/", "https://a.example/", "https://b.example/"]
        status, body = self._post(json.dumps({"urls": urls}).encode(), path="/fetch")
        self.assertEqual(status, 200)
        self.assertEqual(seen, ["https://a.example/", "https://b.example/"])
        self.assertEqual(len(body), 2)


class ScoutProxyKnob(unittest.TestCase):
    """SCOUT_PROXY + SCOUT_PROXY_KEEP_LAN_DIRECT knob (network-sandbox retrofit)."""

    KEYS = ("SCOUT_PROXY", "SCOUT_PROXY_KEEP_LAN_DIRECT", "SCOUT_PROXY_LAN_HOSTS", "NO_PROXY")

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

    def test_untouched_without_scout_proxy(self):
        self._patch_env()
        env = app._runner_env()
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertNotIn("HTTP_PROXY", env)

    def test_proxy_without_lan_hosts_keeps_only_loopback_direct(self):
        self._patch_env(SCOUT_PROXY="http://egress-proxy:3128")
        env = app._runner_env()
        self.assertEqual(env["HTTPS_PROXY"], "http://egress-proxy:3128")
        self.assertIn("localhost", env["NO_PROXY"])
        self.assertNotIn("192.168.100.100", env["NO_PROXY"])

    def test_proxy_lan_hosts_bypass_proxy_by_default(self):
        self._patch_env(SCOUT_PROXY="http://egress-proxy:3128",
                        SCOUT_PROXY_LAN_HOSTS="192.168.100.100, example.local ,")
        env = app._runner_env()
        self.assertEqual(env["HTTP_PROXY"], "http://egress-proxy:3128")
        self.assertIn("192.168.100.100", env["NO_PROXY"])
        self.assertIn("example.local", env["NO_PROXY"])

    def test_proxy_keep_lan_direct_false_proxies_litellm(self):
        self._patch_env(SCOUT_PROXY="http://egress-proxy:3128",
                        SCOUT_PROXY_LAN_HOSTS="192.168.100.100",
                        SCOUT_PROXY_KEEP_LAN_DIRECT="false")
        env = app._runner_env()
        self.assertEqual(env["HTTP_PROXY"], "http://egress-proxy:3128")
        self.assertNotIn("192.168.100.100", env["NO_PROXY"])
        self.assertIn("localhost", env["NO_PROXY"])


class StartupChecks(unittest.TestCase):
    def test_missing_token_reported(self):
        original = app.RESEARCH_TOKEN
        app.RESEARCH_TOKEN = ""
        self.addCleanup(setattr, app, "RESEARCH_TOKEN", original)
        missing = app._startup_missing()
        self.assertTrue(any("RESEARCH_TOKEN" in m for m in missing))

    def test_missing_bun_reported(self):
        original = app.SCOUT_BUN
        app.SCOUT_BUN = "/nonexistent/bun"
        self.addCleanup(setattr, app, "SCOUT_BUN", original)
        missing = app._startup_missing()
        self.assertTrue(any("SCOUT_BUN" in m for m in missing))

    def test_missing_runner_script_reported(self):
        original = app.RUNNER_DIR
        app.RUNNER_DIR = original / "does-not-exist"
        self.addCleanup(setattr, app, "RUNNER_DIR", original)
        missing = app._startup_missing()
        self.assertTrue(any("runner script" in m for m in missing))

    def test_current_environment_passes(self):
        original = app.RESEARCH_TOKEN
        app.RESEARCH_TOKEN = "test-token"
        self.addCleanup(setattr, app, "RESEARCH_TOKEN", original)
        self.assertEqual(app._startup_missing(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
