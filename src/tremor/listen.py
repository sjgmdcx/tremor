"""HTTP servers a pod runs beside its main work, such as the runner's endpoints."""

from __future__ import annotations

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Server(ThreadingHTTPServer):
    daemon_threads = True


class _DualStackServer(_Server):
    """Listens on IPv4 and IPv6, so it is reachable whichever the cluster uses."""

    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def serve_background(
    handler: type[BaseHTTPRequestHandler], port: int, *, name: str, bind: str = ""
) -> ThreadingHTTPServer:
    """Serve on a background thread, on every address unless ``bind``."""
    dual = not bind and socket.has_dualstack_ipv6()
    server = (_DualStackServer if dual else _Server)((bind, port), handler)
    threading.Thread(target=server.serve_forever, name=name, daemon=True).start()
    return server
