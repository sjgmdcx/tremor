"""MCP over Streamable HTTP, for the read tools only. Standard library, no extra dependency.

One endpoint, ``/mcp``. POST carries one JSON-RPC message and gets one JSON reply. There is
no server-to-client stream, so GET answers 405, which the transport allows. Sessions start
at ``initialize`` and end on DELETE or after an idle timeout.

Guard rails, all enforced here rather than left to deployment:

- Every request needs ``Authorization: Bearer <token>``, with the token taken from
  ``TREMOR_MCP_TOKEN``. There is no unauthenticated mode, on loopback or anywhere else.
- The default bind is 127.0.0.1. Any other address needs ``allow_remote`` and TLS.
- The Host header must name the bind address, a loopback name or an allowed host, and an
  Origin header, when present, must be on an explicit list that is empty by default. Both
  checks come before the token check, as the transport's DNS rebinding warning asks.
- The server must be read-only. The gated run tool stays on stdio.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import ssl
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from tremor.mcp_server import SUPPORTED_PROTOCOL_VERSIONS, MCPServer

log = logging.getLogger("tremor.mcp")

TOKEN_ENV = "TREMOR_MCP_TOKEN"  # noqa: S105 (a variable name, not a secret)
MIN_TOKEN_LENGTH = 32
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
ENDPOINT = "/mcp"
MAX_BODY_BYTES = 1024 * 1024
#: An oversized body up to this size is read and dropped before the 413, so the client
#: is not still sending when the server closes and sees a broken pipe instead of the
#: answer. Beyond it the connection is closed without reading.
DRAIN_LIMIT_BYTES = 8 * 1024 * 1024
MAX_SESSIONS = 64
SESSION_IDLE_SECONDS = 3600.0
#: When the store is full, a session unused this long gives way to a new one. Many clients
#: never send DELETE. One that comes back gets 404 and starts again, as the transport says.
SESSION_YIELD_SECONDS = 60.0
#: How often the certificate files are checked for a renewal.
CERT_CHECK_SECONDS = 60.0
REQUEST_TIMEOUT_SECONDS = 30.0
_LOOPBACK_NAMES = ("localhost", "127.0.0.1", "::1")


class HTTPConfigError(Exception):
    """The HTTP settings are unsafe or incomplete. Nothing was bound."""


@dataclass(frozen=True)
class HTTPSettings:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    token: str | None = None
    allow_remote: bool = False
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    tls_cert: str | None = None
    tls_key: str | None = None


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_settings(settings: HTTPSettings) -> None:
    """Refuse settings that would expose the server without its guard rails."""
    # A Secret made from a file keeps the file's last newline, which no client can send.
    token = (settings.token or "").strip()
    if not token:
        raise HTTPConfigError(
            f"set {TOKEN_ENV} to a bearer token; there is no unauthenticated mode"
        )
    if len(token) < MIN_TOKEN_LENGTH:
        raise HTTPConfigError(
            f"{TOKEN_ENV} must be at least {MIN_TOKEN_LENGTH} characters, "
            "for example from `python -c 'import secrets; print(secrets.token_urlsafe(32))'`"
        )
    if bool(settings.tls_cert) != bool(settings.tls_key):
        raise HTTPConfigError("--tls-cert and --tls-key must be given together")
    if not is_loopback(settings.host):
        if not settings.allow_remote:
            raise HTTPConfigError(
                f"{settings.host} is not a loopback address; pass --allow-remote to bind it"
            )
        if not settings.tls_cert:
            raise HTTPConfigError(
                "a non-loopback bind needs --tls-cert and --tls-key, so the token is not "
                "sent in clear text"
            )


class SessionStore:
    """Session ids mapped to the negotiated protocol version, with idle expiry and a cap."""

    def __init__(
        self,
        *,
        idle_seconds: float = SESSION_IDLE_SECONDS,
        max_sessions: int = MAX_SESSIONS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._idle = idle_seconds
        self._max = max_sessions
        self._clock = clock
        self._lock = threading.Lock()
        self._sessions: dict[str, tuple[str, float]] = {}

    def _expire(self, now: float) -> None:
        for sid in [s for s, (_, seen) in self._sessions.items() if now - seen > self._idle]:
            del self._sessions[sid]

    def create(self, version: str) -> str | None:
        """Return a new id, or None when the store is full of sessions in use."""
        with self._lock:
            now = self._clock()
            self._expire(now)
            if len(self._sessions) >= self._max:
                oldest = min(self._sessions, key=lambda s: self._sessions[s][1])
                if now - self._sessions[oldest][1] < SESSION_YIELD_SECONDS:
                    return None
                del self._sessions[oldest]
            sid = secrets.token_urlsafe(32)
            self._sessions[sid] = (version, now)
            return sid

    def get(self, sid: str) -> str | None:
        with self._lock:
            now = self._clock()
            self._expire(now)
            found = self._sessions.get(sid)
            if found is None:
                return None
            self._sessions[sid] = (found[0], now)
            return found[0]

    def delete(self, sid: str) -> bool:
        with self._lock:
            return self._sessions.pop(sid, None) is not None


class _HTTPServer(ThreadingHTTPServer):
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


class _HTTPServer6(_HTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self) -> None:
        if self.server_address[0] == "::":
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


class Certificate:
    """The server's certificate, read again when its files change, as when it is renewed."""

    def __init__(self, cert: str, key: str) -> None:
        self._files = (cert, key)
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._loaded = self._stamp()
        self.context.load_cert_chain(cert, key)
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


def host_name(header: str) -> str:
    """The name part of a Host header, without port or IPv6 brackets."""
    value = header.strip().lower()
    if value.startswith("["):
        return value[1:].split("]", 1)[0]
    if value.count(":") == 1:
        return value.split(":", 1)[0]
    return value


def _jsonrpc_error(code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}}


def make_http_server(mcp: MCPServer, settings: HTTPSettings) -> ThreadingHTTPServer:
    """Check the settings, then bind. Call ``serve_forever`` on the result."""
    check_settings(settings)
    if not mcp.read_only:
        raise HTTPConfigError("the HTTP transport serves a read-only server only")
    token = (settings.token or "").strip()
    hosts = {settings.host.lower(), *(h.lower() for h in settings.allowed_hosts)}
    if is_loopback(settings.host):
        hosts.update(_LOOPBACK_NAMES)
    origins = set(settings.allowed_origins)
    sessions = SessionStore()

    class _Handler(BaseHTTPRequestHandler):
        server_version = "tremor-mcp"
        sys_version = ""
        timeout = REQUEST_TIMEOUT_SECONDS

        # Replies

        def _send(
            self,
            status: int,
            body: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            data = json.dumps(body).encode() if body is not None else b""
            self.send_response(status)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            if body is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if data:
                self.wfile.write(data)

        def _refuse(self, status: int, message: str, code: int = -32600) -> None:
            extra = {"WWW-Authenticate": 'Bearer realm="tremor"'} if status == 401 else None
            self._send(status, _jsonrpc_error(code, message), extra)

        # Checks shared by every method

        def _admitted(self) -> bool:
            if self.path.split("?", 1)[0] != ENDPOINT:
                self._refuse(404, "not found")
                return False
            if host_name(self.headers.get("Host", "")) not in hosts:
                self._refuse(403, "host not allowed")
                return False
            origin = self.headers.get("Origin")
            if origin is not None and origin not in origins:
                self._refuse(403, "origin not allowed")
                return False
            scheme, _, presented = self.headers.get("Authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not hmac.compare_digest(
                presented.strip().encode(), token.encode()
            ):
                self._refuse(401, "missing or wrong bearer token")
                return False
            version = self.headers.get("MCP-Protocol-Version")
            if version is not None and version not in SUPPORTED_PROTOCOL_VERSIONS:
                self._refuse(400, f"unsupported MCP-Protocol-Version: {version}")
                return False
            return True

        def _session(self) -> str | None:
            """The caller's live session id, or None after sending the error."""
            sid = self.headers.get("Mcp-Session-Id")
            if not sid:
                self._refuse(400, "missing Mcp-Session-Id; send initialize first")
                return None
            if sessions.get(sid) is None:
                self._refuse(404, "unknown or expired session")
                return None
            return sid

        # Methods

        def do_GET(self) -> None:
            if self._admitted():
                self._send(405, None, {"Allow": "POST, DELETE"})

        def do_DELETE(self) -> None:
            if not self._admitted():
                return
            sid = self.headers.get("Mcp-Session-Id")
            if not sid:
                self._refuse(400, "missing Mcp-Session-Id")
            elif sessions.delete(sid):
                self._send(204)
            else:
                self._refuse(404, "unknown or expired session")

        def do_PUT(self) -> None:
            if self._admitted():
                self._send(405, None, {"Allow": "POST, DELETE"})

        do_PATCH = do_PUT

        def do_POST(self) -> None:
            if not self._admitted():
                return
            content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                self._refuse(415, "Content-Type must be application/json")
                return
            accept = self.headers.get("Accept", "").lower()
            if "application/json" not in accept and "*/*" not in accept:
                self._refuse(406, "Accept must include application/json")
                return
            length_header = self.headers.get("Content-Length")
            if length_header is None or not length_header.isdigit():
                self._refuse(411, "Content-Length required")
                return
            length = int(length_header)
            if length > MAX_BODY_BYTES:
                if length <= DRAIN_LIMIT_BYTES:
                    remaining = length
                    while remaining > 0:
                        chunk = self.rfile.read(min(remaining, 64 * 1024))
                        if not chunk:
                            break
                        remaining -= len(chunk)
                self.close_connection = True
                self._refuse(413, "body too large")
                return
            try:
                message = json.loads(self.rfile.read(length))
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._refuse(400, "parse error", -32700)
                return
            if not isinstance(message, dict):
                self._refuse(400, "send one JSON-RPC message per request; batches are refused")
                return
            if message.get("method") == "initialize" and message.get("id") is not None:
                self._initialize(message)
                return
            if self._session() is None:
                return
            if "method" not in message or message.get("id") is None:
                self._send(202)  # a notification or a client's response: nothing to say
                return
            reply = mcp.handle(message)
            if reply is None:
                self._send(202)
            else:
                self._send(200, reply)

        def _initialize(self, message: dict[str, Any]) -> None:
            reply = mcp.handle(message)
            if reply is None or "result" not in reply:
                self._send(400, reply or _jsonrpc_error(-32600, "invalid initialize"))
                return
            sid = sessions.create(str(reply["result"]["protocolVersion"]))
            if sid is None:
                self._refuse(503, "too many open sessions; close one with DELETE")
                return
            self._send(200, reply, {"Mcp-Session-Id": sid})

    certificate = None
    if settings.tls_cert and settings.tls_key:
        try:
            certificate = Certificate(settings.tls_cert, settings.tls_key)
        except OSError as exc:  # ssl.SSLError is one
            raise HTTPConfigError(f"cannot load TLS certificate or key: {exc}") from exc
    # "::" means every address, so without IPv6 it is every IPv4 address.
    every = settings.host == "::" and not socket.has_dualstack_ipv6()
    host = "0.0.0.0" if every else settings.host  # noqa: S104 (check_settings allowed it)
    httpd = (_HTTPServer6 if ":" in host else _HTTPServer)((host, settings.port), _Handler)
    if certificate is not None:
        httpd.certificate = certificate
        # The handshake runs on first read, in the request's own thread and under its
        # timeout, so a slow client cannot hold up accepting others.
        httpd.socket = certificate.context.wrap_socket(
            httpd.socket, server_side=True, do_handshake_on_connect=False
        )
    return httpd
