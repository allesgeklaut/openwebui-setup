"""Minimal TCP forwarder: expose the sandboxed deep-research service.

Docker silently skips port publishing for containers on internal-only
networks (verified live on this host), so the reports UI cannot be published
from the deep-research container itself. This process is the one dumb hop:
a raw byte pipe from a publishable network to the sandboxed service. No
logic, no agent code; capability URLs and token auth remain enforced by the
deep-research service behind it.

Stdlib only.
"""

from __future__ import annotations

import os
import socket
import socketserver
import threading

FORWARD_HOST = os.environ.get("FORWARD_HOST", "deep-research")
FORWARD_PORT = int(os.environ.get("FORWARD_PORT", "8300"))
FORWARD_LISTEN_PORT = int(os.environ.get("FORWARD_LISTEN_PORT", "8300"))


class ForwardHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        try:
            upstream = socket.create_connection((FORWARD_HOST, FORWARD_PORT), timeout=10)
        except OSError:
            return

        def pump(source: socket.socket, sink: socket.socket) -> None:
            try:
                while True:
                    data = source.recv(65536)
                    if not data:
                        break
                    sink.sendall(data)
            except OSError:
                pass
            finally:
                try:
                    sink.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        threads = [
            threading.Thread(target=pump, args=(self.request, upstream), daemon=True),
            threading.Thread(target=pump, args=(upstream, self.request), daemon=True),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        upstream.close()


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


if __name__ == "__main__":
    with Server(("0.0.0.0", FORWARD_LISTEN_PORT), ForwardHandler) as server:
        print(
            f"forwarding 0.0.0.0:{FORWARD_LISTEN_PORT} -> {FORWARD_HOST}:{FORWARD_PORT}",
            flush=True,
        )
        server.serve_forever()
