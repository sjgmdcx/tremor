"""HTTP servers that speak TLS and pick up a renewed certificate without a restart."""

from __future__ import annotations

import logging
import os
import socket
import ssl
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

log = logging.getLogger("tremor.https")

#: How often the certificate files are checked for a renewal.
CERT_CHECK_SECONDS = 60.0


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    certificate: Certificate | None = None

    def service_actions(self) -> None:
        if self.certificate is not None:
            self.certificate.reload_if_renewed()

    def handle_error(self, request: Any, client_address: Any) -> None:
        """One line for a client that hung up or failed the handshake, not a traceback."""
        problem = sys.exc_info()[1]
        if isinstance(problem, OSError):
            log.info("connection from %s failed: %s", client_address[0], problem)
        else:
            super().handle_error(request, client_address)


class _Server6(_Server):
    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        if self.server_address[0] == "::":
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


class Certificate:
    """The server's certificate, read again when its files change, as when it is renewed.

    With ``client_ca``, only a client whose certificate that authority signed gets through
    the handshake. A new authority is read on restart, not on renewal.
    """

    def __init__(self, cert: str, key: str, client_ca: str | None = None) -> None:
        self._files = (cert, key)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._loaded = self._stamp()
        self.context.load_cert_chain(cert, key)
        if client_ca is not None:
            self.context.load_verify_locations(cafile=client_ca)
            self.context.verify_mode = ssl.CERT_REQUIRED
        self._next = time.monotonic() + CERT_CHECK_SECONDS

    def _stamp(self) -> list[tuple[int, int, int]]:
        found = [os.stat(path) for path in self._files]
        return [(info.st_ino, info.st_mtime_ns, info.st_size) for info in found]

    def reload_if_renewed(self) -> None:
        if time.monotonic() < self._next:
            return
        self._next = time.monotonic() + CERT_CHECK_SECONDS
        try:
            stamp = self._stamp()
            if stamp == self._loaded:
                return
            # Into a spare context first: a bad pair must not replace one that works.
            ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(*self._files)
            self.context.load_cert_chain(*self._files)
        except OSError as exc:  # ssl.SSLError is one
            log.warning("cannot load the renewed TLS certificate, keeping the old one: %s", exc)
            return
        self._loaded = stamp
        log.info("loaded the renewed TLS certificate")


def tls_server(
    handler: type[BaseHTTPRequestHandler],
    host: str,
    port: int,
    certificate: Certificate | None,
) -> ThreadingHTTPServer:
    """Bind, with TLS if there is a certificate. Call ``serve_forever`` on the result."""
    # "::" means every address, so without IPv6 it is every IPv4 address.
    every = host == "::" and not socket.has_dualstack_ipv6()
    address = "0.0.0.0" if every else host  # noqa: S104 (the caller allowed it)
    httpd = (_Server6 if ":" in address else _Server)((address, port), handler)
    if certificate is not None:
        httpd.certificate = certificate
        # The handshake runs on first read, in the request's own thread and under its
        # timeout, so a slow client cannot hold up accepting others.
        httpd.socket = certificate.context.wrap_socket(
            httpd.socket, server_side=True, do_handshake_on_connect=False
        )
    return httpd
