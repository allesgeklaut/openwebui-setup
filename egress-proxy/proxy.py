"""Allowlisting HTTP egress proxy for the sandboxed agent containers.

Sits between internal-only compose networks (no external gateway) and the
outside world. The agent containers route ALL outbound traffic through this
proxy (HTTP_PROXY/HTTPS_PROXY), so it is the single choke point:

  * HTTPS: CONNECT tunneling (bun/urllib style proxies)
  * HTTP : absolute-URI request forwarding
  * ALLOW: any globally-routable public target, plus an explicit
    host:port allowlist (EP_ALLOW) for private services the agents
    need, e.g. the litellm gateway on the LAN host (compose passes
    ${LAN_IP}:4000)
  * DENY : everything else -- loopback, RFC1918, link-local, and any
    hostname that resolves (even partially) to a non-global address

Stdlib only; one thread per connection; no caching, no CONNECT methods
beyond tunneling, no administrative interface.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(stream=sys.stdout, level=os.environ.get("LOG_LEVEL", "INFO"))
log = logging.getLogger("egress-proxy")

EP_PORT = int(os.environ.get("EP_PORT", "3128"))
# Private-services allowlist. Default empty = fail-closed: without EP_ALLOW
# no private target is reachable, only public internet.
EP_ALLOW = os.environ.get("EP_ALLOW", "")
EP_TIMEOUT = float(os.environ.get("EP_TIMEOUT", "20"))


def _parse_allowlist(raw: str) -> list[tuple[str, int]]:
    entries: list[tuple[str, int]] = []
    for chunk in raw.split(","):
        chunk = chunk.strip().lower()
        if not chunk:
            continue
        host, sep, port = chunk.rpartition(":")
        if not sep or not host or not port.isdigit():
            log.error("ignoring malformed EP_ALLOW entry: %r", chunk)
            continue
        entries.append((host.strip("[]"), int(port)))
    return entries


ALLOWLIST = _parse_allowlist(EP_ALLOW)


def resolve_target(host: str, port: int) -> str | None:
    """The address to connect to for host:port, or None when denied.

    Resolution happens exactly once here and the resulting literal address
    is what the handler connects to. A hostname that re-resolves to another
    address between check and connect (DNS rebinding) therefore cannot swap
    a public target for a private one: the connect never resolves again.
    """
    host = host.strip().strip("[]").lower()
    allowlisted = any(
        host == allowed_host and port == allowed_port
        for allowed_host, allowed_port in ALLOWLIST
    )
    try:
        infos = socket.getaddrinfo(host, port)
    except (OSError, UnicodeError):
        return None
    addresses: list[str] = []
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            return None
        if not allowlisted and not address.is_global:
            return None
        addresses.append(str(address))
    return addresses[0] if addresses else None


def target_allowed(host: str, port: int) -> bool:
    """True when the proxy may connect to host:port (see resolve_target)."""
    return resolve_target(host, port) is not None


def _relay(client: socket.socket, upstream: socket.socket) -> None:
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

    t1 = threading.Thread(target=pump, args=(client, upstream), daemon=True)
    t2 = threading.Thread(target=pump, args=(upstream, client), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()


class Handler(BaseHTTPRequestHandler):
    server_version = "egress-proxy/1.0"
    protocol_version = "HTTP/1.1"

    def _deny(self, status: int, message: str) -> None:
        body = f"{message}\n".encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _split_target(self) -> tuple[str, int] | None:
        try:
            host, _, port = self.path.rpartition(":")
            port_i = int(port)
            if not host or port_i <= 0:
                raise ValueError
            return host, port_i
        except ValueError:
            return None

    def do_CONNECT(self):  # noqa: N802
        target = self._split_target()
        if target is None:
            self._deny(400, "bad CONNECT target")
            return
        host, port = target
        pinned = resolve_target(host, port)
        if pinned is None:
            log.info("DENY  CONNECT %s:%s", host, port)
            self._deny(403, f"egress denied: {host}:{port}")
            return
        try:
            upstream = socket.create_connection((pinned, port), timeout=EP_TIMEOUT)
        except OSError as exc:
            log.info("FAIL  CONNECT %s:%s -> %s %s", host, port, pinned, exc)
            self._deny(502, f"upstream connect failed: {exc}")
            return
        # The connect timeout must not linger as a read timeout: long silent
        # phases (e.g. a 20s+ model prefill between connect and first byte)
        # are legitimate, and a lingering timeout silently resets them.
        upstream.settimeout(None)
        log.info("ALLOW CONNECT %s:%s -> %s", host, port, pinned)
        self.send_response(200, "Connection Established")
        self.end_headers()
        try:
            _relay(self.connection, upstream)
        finally:
            try:
                upstream.close()
            except OSError:
                pass
        self.close_connection = True

    def _proxy_http(self) -> None:
        # Absolute-URI request form (plain HTTP through an http proxy).
        url = self.path
        scheme = url.split("://", 1)[0].lower() if "://" in url else ""
        if scheme != "http":
            self._deny(403, f"scheme denied: {scheme or 'origin-form'}")
            return
        rest = url.split("://", 1)[1]
        hostpart, slash, path = rest.partition("/")
        if "@" in hostpart:  # drop userinfo
            hostpart = hostpart.rsplit("@", 1)[1]
        host, _, port_s = hostpart.partition(":")
        port = int(port_s) if port_s.isdigit() else 80
        pinned = resolve_target(host, port)
        if pinned is None:
            log.info("DENY  %s %s:%s", self.command, host, port)
            self._deny(403, f"egress denied: {host}:{port}")
            return
        try:
            upstream = socket.create_connection((pinned, port), timeout=EP_TIMEOUT)
        except OSError as exc:
            log.info("FAIL  %s %s:%s -> %s %s", self.command, host, port, pinned, exc)
            self._deny(502, f"upstream connect failed: {exc}")
            return
        # Same as CONNECT: no read timeout after connect (silent prefills ok).
        upstream.settimeout(None)
        log.info("ALLOW %s %s:%s -> %s", self.command, host, port, pinned)
        request_line = f"{self.command} /{path} HTTP/1.1\r\n" if slash else f"{self.command} / HTTP/1.1\r\n"
        headers = "".join(
            f"{key}: {value}\r\n"
            for key, value in self.headers.items()
            if key.lower() not in ("proxy-connection", "connection")
        )
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        body = self.rfile.read(length) if length > 0 else b""
        try:
            upstream.sendall(
                request_line.encode("latin-1")
                + headers.encode("latin-1")
                + b"Connection: close\r\n\r\n"
                + body
            )
            # Raw relay of the response; client gets exactly the upstream bytes.
            while True:
                data = upstream.recv(65536)
                if not data:
                    break
                self.wfile.write(data)
                self.wfile.flush()
        except OSError:
            pass
        finally:
            try:
                upstream.close()
            except OSError:
                pass
        self.close_connection = True

    def do_GET(self):  # noqa: N802
        self._proxy_http()

    def do_POST(self):  # noqa: N802
        self._proxy_http()

    def do_PUT(self):  # noqa: N802
        self._proxy_http()

    def do_DELETE(self):  # noqa: N802
        self._proxy_http()

    def do_HEAD(self):  # noqa: N802
        self._proxy_http()

    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", EP_PORT), Handler)
    server.daemon_threads = True
    log.info(
        "egress-proxy listening on 0.0.0.0:%d (allowlist: %s)",
        EP_PORT, ", ".join(f"{h}:{p}" for h, p in ALLOWLIST) or "public-only",
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
