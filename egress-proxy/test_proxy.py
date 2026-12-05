"""Offline tests for the allowlisting egress proxy.

No real internet access: DNS is monkeypatched for the decision tests, and
the tunnel/forward tests run against a local echo server reached through an
explicitly allowlisted 127.0.0.1 entry.
Run: python3 test_proxy.py
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import proxy  # noqa: E402


def _resolve_to(ip: str):
    def fake_getaddrinfo(host, port):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]
    return fake_getaddrinfo


class TargetAllowed(unittest.TestCase):
    def setUp(self):
        self._orig = proxy.socket.getaddrinfo
        self._orig_allowlist = list(proxy.ALLOWLIST)

    def tearDown(self):
        proxy.socket.getaddrinfo = self._orig
        proxy.ALLOWLIST = self._orig_allowlist

    def test_public_ip_allowed(self):
        proxy.socket.getaddrinfo = _resolve_to("93.184.216.34")
        self.assertTrue(proxy.target_allowed("example.com", 443))

    def test_private_ip_denied(self):
        proxy.socket.getaddrinfo = _resolve_to("192.168.1.10")
        self.assertFalse(proxy.target_allowed("nas.local", 5000))

    def test_loopback_denied(self):
        proxy.socket.getaddrinfo = _resolve_to("127.0.0.1")
        self.assertFalse(proxy.target_allowed("localhost", 8080))

    def test_docker_gateway_denied(self):
        proxy.socket.getaddrinfo = _resolve_to("172.17.0.1")
        self.assertFalse(proxy.target_allowed("gateway", 8080))

    def test_dns_failure_denied(self):
        def boom(host, port):
            raise OSError("no dns")
        proxy.socket.getaddrinfo = boom
        self.assertFalse(proxy.target_allowed("nope.invalid", 443))

    def test_mixed_resolution_denied(self):
        def mixed(host, port):
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.5", 0)),
            ]
        proxy.socket.getaddrinfo = mixed
        self.assertFalse(proxy.target_allowed("rebind.example", 443))

    def test_rebinding_answer_gets_pinned(self):
        # Attacker answers public first, private on a second lookup. The
        # resolver pinning must hand the connect path the public literal:
        # no second resolution happens, so the swap cannot occur (TOCTOU
        # regression test for the LAN seal).
        import ipaddress

        answers = iter([
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.10", 0))],
        ])
        proxy.socket.getaddrinfo = lambda host, port: next(answers)
        pinned = proxy.resolve_target("evil.example", 443)
        self.assertEqual(pinned, "93.184.216.34")
        # The pinned value is a literal: create_connection() never sees a
        # hostname, so it cannot re-resolve to the private answer.
        self.assertIsInstance(ipaddress.ip_address(pinned), ipaddress.IPv4Address)

    def test_allowlisted_private_target_allowed(self):
        proxy.ALLOWLIST = [("192.168.100.100", 4000)]
        self.assertTrue(proxy.target_allowed("192.168.100.100", 4000))

    def test_allowlisted_host_wrong_port_denied(self):
        proxy.ALLOWLIST = [("192.168.100.100", 4000)]
        self.assertFalse(proxy.target_allowed("192.168.100.100", 4001))

    def test_allowlist_requires_port_match(self):
        proxy.ALLOWLIST = [("litellm", 4000)]
        proxy.socket.getaddrinfo = _resolve_to("192.168.100.100")
        # allowlist matched by NAME, still allowed without resolution
        self.assertTrue(proxy.target_allowed("litellm", 4000))

    def test_parse_allowlist_malformed_entries_skipped(self):
        entries = proxy._parse_allowlist("192.168.100.100:4000, bad, :80, host:x")
        self.assertEqual(entries, [("192.168.100.100", 4000)])

    def test_default_allowlist_is_fail_closed(self):
        # EP_ALLOW unset/empty -> no private target reachable, only public.
        self.assertEqual(proxy._parse_allowlist(""), [])
        proxy.ALLOWLIST = []
        self.assertFalse(proxy.target_allowed("192.168.100.100", 4000))


class _EchoHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = b"echo-ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


class ProxyTunnel(unittest.TestCase):
    """End-to-end through a real proxy instance on an ephemeral port."""

    @classmethod
    def setUpClass(cls):
        cls.echo = ThreadingHTTPServer(("127.0.0.1", 0), _EchoHandler)
        cls.echo_port = cls.echo.server_port
        threading.Thread(target=cls.echo.serve_forever, daemon=True).start()

        cls.proxy = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
        cls.proxy_port = cls.proxy.server_port
        threading.Thread(target=cls.proxy.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.echo.shutdown()
        cls.proxy.shutdown()
        cls.echo.server_close()
        cls.proxy.server_close()

    def _allow_loopback(self):
        self._orig_allowlist = list(proxy.ALLOWLIST)
        self.addCleanup(setattr, proxy, "ALLOWLIST", self._orig_allowlist)
        proxy.ALLOWLIST = [("127.0.0.1", self.echo_port)]

    def test_connect_tunnel_roundtrip(self):
        self._allow_loopback()
        with socket.create_connection(("127.0.0.1", self.proxy_port), timeout=5) as sock:
            sock.sendall(f"CONNECT 127.0.0.1:{self.echo_port} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            response = sock.recv(1024)
            self.assertIn(b"200", response)
            sock.sendall(b"GET / HTTP/1.1\r\nHost: echo\r\nConnection: close\r\n\r\n")
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        self.assertIn(b"echo-ok", data)

    def test_connect_denied_without_allowlist(self):
        with socket.create_connection(("127.0.0.1", self.proxy_port), timeout=5) as sock:
            sock.sendall(f"CONNECT 127.0.0.1:{self.echo_port} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            response = sock.recv(1024)
            self.assertIn(b"403", response)

    def test_http_forward_roundtrip(self):
        self._allow_loopback()
        with socket.create_connection(("127.0.0.1", self.proxy_port), timeout=5) as sock:
            request = (
                f"GET http://127.0.0.1:{self.echo_port}/ HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.echo_port}\r\nConnection: close\r\n\r\n"
            )
            sock.sendall(request.encode())
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        self.assertIn(b"echo-ok", data)

    def test_http_forward_denied_for_private_without_allowlist(self):
        with socket.create_connection(("127.0.0.1", self.proxy_port), timeout=5) as sock:
            request = (
                f"GET http://127.0.0.1:{self.echo_port}/ HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.echo_port}\r\nConnection: close\r\n\r\n"
            )
            sock.sendall(request.encode())
            response = sock.recv(1024)
            self.assertIn(b"403", response)


class _SlowUpstreamHandler(BaseHTTPRequestHandler):
    """Stays silent longer than the connect timeout before first byte."""

    def do_GET(self):  # noqa: N802
        time.sleep(0.8)  # > patched EP_TIMEOUT (0.3)
        body = b"slow-ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


class SlowUpstreamTunnel(unittest.TestCase):
    """Regression: the connect timeout must not linger as a read timeout.

    The original bug: create_connection(timeout=EP_TIMEOUT) left the socket
    in timeout mode, so an upstream silent for longer than EP_TIMEOUT (a
    20s+ model prefill) raised socket.timeout mid-relay and silently reset
    the connection -- killing long-context model requests at exactly their
    first big step.
    """

    def test_tunnel_survives_silent_upstream_longer_than_connect_timeout(self):
        slow = ThreadingHTTPServer(("127.0.0.1", 0), _SlowUpstreamHandler)
        slow_port = slow.server_port
        threading.Thread(target=slow.serve_forever, daemon=True).start()
        self.addCleanup(slow.server_close)
        self.addCleanup(slow.shutdown)

        proxy_server = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
        proxy_port = proxy_server.server_port
        threading.Thread(target=proxy_server.serve_forever, daemon=True).start()
        self.addCleanup(proxy_server.server_close)
        self.addCleanup(proxy_server.shutdown)

        orig_timeout = proxy.EP_TIMEOUT
        orig_allowlist = list(proxy.ALLOWLIST)
        proxy.EP_TIMEOUT = 0.3
        proxy.ALLOWLIST = [("127.0.0.1", slow_port)]

        def restore():
            proxy.EP_TIMEOUT = orig_timeout
            proxy.ALLOWLIST = orig_allowlist

        self.addCleanup(restore)

        with socket.create_connection(("127.0.0.1", proxy_port), timeout=5) as sock:
            sock.settimeout(5)
            sock.sendall(f"CONNECT 127.0.0.1:{slow_port} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            self.assertIn(b"200", sock.recv(1024))
            sock.sendall(b"GET / HTTP/1.1\r\nHost: slow\r\nConnection: close\r\n\r\n")
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        self.assertIn(b"slow-ok", data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
