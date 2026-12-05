"""Offline tests for the reports TCP forwarder: bytes round-trip unchanged."""

from __future__ import annotations

import os
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import forward  # noqa: E402


class _UpstreamHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = b"upstream-ok " + self.path.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass


class ForwardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.upstream = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
        cls.upstream_port = cls.upstream.server_port
        threading.Thread(target=cls.upstream.serve_forever, daemon=True).start()

        forward.FORWARD_HOST = "127.0.0.1"
        forward.FORWARD_PORT = cls.upstream_port
        cls.gateway = forward.Server(("127.0.0.1", 0), forward.ForwardHandler)
        cls.gateway_port = cls.gateway.socket.getsockname()[1]
        threading.Thread(target=cls.gateway.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.upstream.shutdown()
        cls.gateway.shutdown()
        cls.upstream.server_close()
        cls.gateway.server_close()

    def _get(self, path: str) -> bytes:
        with socket.create_connection(("127.0.0.1", self.gateway_port), timeout=5) as sock:
            sock.sendall(f"GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n".encode())
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        return data

    def test_roundtrip(self):
        data = self._get("/reports/")
        self.assertIn(b"200", data.splitlines()[0])
        self.assertIn(b"upstream-ok /reports/", data)

    def test_multiple_connections(self):
        results = [self._get(f"/p{i}") for i in range(5)]
        for i, data in enumerate(results):
            self.assertIn(f"upstream-ok /p{i}".encode(), data)


if __name__ == "__main__":
    unittest.main(verbosity=2)
