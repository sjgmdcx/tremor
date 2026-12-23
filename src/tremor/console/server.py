"""Serve the console: one page and a small JSON API, on the standard library's server.

Without ``--sign-in`` the server binds 127.0.0.1, in a pod too, and people reach it with
``kubectl port-forward``: the cluster's own authentication and RBAC decide who may,
whatever the network allows. The Host header must be a loopback name, so a page elsewhere
cannot read reports through the reader's browser by pointing its own name at the port.

With ``--sign-in`` (see :mod:`tremor.console.signin`) it can be published. It then listens
on every address, for a TLS-terminating ingress in front of it, answers only to the host
name in ``console.signIn.url`` and shows nothing to anyone who has not signed in.

Kubernetes probes cannot reach a loopback port, so ``--health-port`` opens a second one
that says only whether the store could be read.
"""

from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import os
import re
import secrets
import signal
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from pydantic import ValidationError

from tremor import __version__
from tremor.console.approvals import (
    SIGNING_KEY_ENV,
    ApprovalRequest,
    Approvals,
    ConflictError,
    NotAnApproverError,
    build_api,
    load_signing_key,
)
from tremor.console.index import RecordError, RunIndex, UnknownRunError, parse_record
from tremor.console.pdf import render_pdf
from tremor.console.signin import (
    CALLBACK,
    CLIENT_SECRET_ENV,
    SignIn,
    SignInRefusedError,
    User,
)
from tremor.console.sources import (
    MARKDOWN,
    RECORD,
    BucketSource,
    DirectorySource,
    ReportSource,
    SourceError,
)
from tremor.console.story import tell
from tremor.mcp_http import host_name, is_loopback
from tremor.toolconfig import ToolConfigError, load_tool_config

HOST = "127.0.0.1"
DEFAULT_PORT = 8080
REQUEST_TIMEOUT_SECONDS = 30.0
MAX_BODY_BYTES = 64 * 1024
log = logging.getLogger("tremor.console")

STATIC = Path(__file__).parent / "static"
NONCE_PLACEHOLDER = "__CSP_NONCE__"
PDF = "report.pdf"

_API = "/api/v1/"
_RUN_PATH = re.compile(r"runs/(?P<run>[^/]+/[^/]+?)(?:/(?P<file>report\.(?:json|md|pdf)))?")
#: The build puts a hash of the content in the name of what it bundles.
_HASHED = re.compile(r"-[\w-]{8}\.\w+$")
_ASSET = re.compile(r"/assets/([A-Za-z0-9_-][A-Za-z0-9._-]*)")
_DOWNLOAD_TYPES = {
    RECORD: "application/json",
    MARKDOWN: "text/markdown; charset=utf-8",
    PDF: "application/pdf",
}


def _policy(nonce: str) -> str:
    return "; ".join(
        [
            "default-src 'none'",
            "script-src 'self'",
            f"style-src 'self' 'nonce-{nonce}'",
            "img-src 'self' data:",
            "font-src 'self'",
            "connect-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ]
    )


class _ReadOnlyHandler(BaseHTTPRequestHandler):
    server_version = "tremor"
    sys_version = ""
    timeout = REQUEST_TIMEOUT_SECONDS

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache: str = "no-store",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        self._send(status, json.dumps(body).encode(), "application/json", headers=headers)

    def _error(self, status: int, message: str, headers: dict[str, str] | None = None) -> None:
        self._json(status, {"error": message}, headers)

    def _refuse_write(self) -> None:
        self.close_connection = True
        self._error(405, "the console is read-only", {"Allow": "GET, HEAD"})

    do_POST = do_PUT = do_PATCH = do_DELETE = _refuse_write

    def do_GET(self) -> None:
        raise NotImplementedError

    def do_HEAD(self) -> None:
        self.do_GET()

    def log_message(self, format: str, *args: Any) -> None:
        """No access log: it would name experiments and grow with every page view."""


def _pdf(index: RunIndex, run: str) -> bytes:
    body = index.read(run, RECORD)
    return render_pdf(parse_record(body), index.summary(run), _sha256(body))


def _sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def make_server(
    index: RunIndex,
    port: int,
    *,
    static: Path = STATIC,
    sign_in: SignIn | None = None,
    approvals: Approvals | None = None,
) -> ThreadingHTTPServer:
    """The console, on 127.0.0.1 unless people sign in. Call ``serve_forever`` on it."""

    class _Handler(_ReadOnlyHandler):
        def _host_allowed(self) -> bool:
            host = self.headers.get("Host", "").strip().lower()
            if sign_in is None:
                if is_loopback(host_name(host)):
                    return True
                self._error(403, "host not allowed; open the console as localhost")
                return False
            if host == sign_in.host:
                return True
            self._error(403, f"host not allowed; open the console at {sign_in.origin}")
            return False

        def _user(self) -> User | None:
            return sign_in.user(self.headers.get("Cookie")) if sign_in is not None else None

        def do_POST(self) -> None:
            if sign_in is None:
                self._refuse_write()
                return
            # The body is not always read, so the connection cannot carry another request.
            self.close_connection = True
            if not self._host_allowed():
                return
            if self.headers.get("Origin", "").lower() != sign_in.origin:
                self._error(403, "only the console's own page may do this")
                return
            if urlsplit(self.path).path == "/auth/logout":
                cookie = sign_in.end(self.headers.get("Cookie"))
                self._json(200, {"ok": True}, {"Set-Cookie": cookie})
                return
            user = self._user()
            if user is None:
                self._error(401, "sign in to use this console")
            elif approvals is not None and urlsplit(self.path).path == f"{_API}approvals":
                self._approve(approvals, user)
            else:
                self._refuse_write()

        def _body(self) -> bytes | None:
            """The request's JSON, or None once the reason it is refused has been sent."""
            kind = self.headers.get("Content-Type", "").partition(";")[0].strip().lower()
            length = self.headers.get("Content-Length", "")
            if kind != "application/json":
                self._error(415, "send application/json")
            elif not (length.isascii() and length.isdigit()):
                self._error(411, "say how long the body is")
            elif int(length) > MAX_BODY_BYTES:
                self._error(413, "the request is too large")
            else:
                return self.rfile.read(int(length))
            return None

        def _approve(self, approvals: Approvals, user: User) -> None:
            body = self._body()
            if body is None:
                return
            try:
                request = ApprovalRequest.model_validate_json(body)
            except ValidationError:
                self._error(400, "send experiment, specHash and an optional note")
                return
            try:
                name, created = approvals.approve(user, request)
            except NotAnApproverError as exc:
                self._error(403, str(exc))
            except ConflictError as exc:
                self._error(409, str(exc))
            except SourceError as exc:
                self._error(502, str(exc))
            else:
                self._json(201 if created else 200, {"approval": name})

        def _auth(self, provider: SignIn, path: str, query: str) -> None:
            try:
                if path == "/auth/login":
                    location, cookie = provider.start()
                    self._redirect(location, [cookie])
                elif path == CALLBACK:
                    answer = dict(parse_qsl(query))
                    cookies = provider.finish(answer, self.headers.get("Cookie"))
                    self._redirect("/", cookies)
                else:
                    self._error(404, "not found")
            except SignInRefusedError as exc:
                log.info("sign-in refused: %s", exc)
                text = f"You are not signed in: {exc}.\n\nTry again: {provider.origin}\n"
                self._send(403, text.encode(), "text/plain; charset=utf-8")

        def _redirect(self, location: str, cookies: list[str]) -> None:
            self.send_response(302)
            self.send_header("Location", location)
            for cookie in cookies:
                self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()

        def do_GET(self) -> None:
            if not self._host_allowed():
                return
            path, query = urlsplit(self.path).path, urlsplit(self.path).query
            try:
                if sign_in is not None and path.startswith("/auth/"):
                    self._auth(sign_in, path, query)
                elif path.startswith(_API) and sign_in is not None and self._user() is None:
                    self._error(401, "sign in to use this console")
                elif path == f"{_API}me":
                    self._me(self._user())
                elif path == f"{_API}approvals":
                    self._approvals(self._user())
                elif path in {"/", "/index.html"}:
                    self._page()
                elif path.startswith(_API):
                    self._api(path[len(_API) :])
                else:
                    self._asset(path)
            except UnknownRunError as exc:
                self._error(404, str(exc))
            except RecordError as exc:
                self._error(422, str(exc))
            except SourceError as exc:
                self._error(502, str(exc))

        def _approvals(self, user: User | None) -> None:
            if approvals is None or user is None:
                self._error(404, "this console does not take approvals")
            else:
                self._json(200, approvals.overview(user))

        def _me(self, user: User | None) -> None:
            self._json(
                200,
                {
                    "signIn": sign_in is not None,
                    "user": user.identity if user else None,
                    "approver": user.approver if user else None,
                    "approvals": approvals is not None,
                },
            )

        def _page(self) -> None:
            try:
                page = (static / "index.html").read_text(encoding="utf-8")
            except FileNotFoundError:
                message = b"The console page is not built. Run: make console\n"
                self._send(503, message, "text/plain; charset=utf-8")
                return
            nonce = secrets.token_urlsafe(16)
            self._send(
                200,
                page.replace(NONCE_PLACEHOLDER, nonce).encode(),
                "text/html; charset=utf-8",
                headers={"Content-Security-Policy": _policy(nonce)},
            )

        def _asset(self, path: str) -> None:
            match = _ASSET.fullmatch(path)
            file = static / "assets" / match[1] if match else None
            if file is None or not file.is_file():
                self._error(404, "not found")
                return
            kind = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
            if kind.startswith("text/"):
                kind += "; charset=utf-8"
            cache = "public, max-age=31536000, immutable" if _HASHED.search(path) else "no-cache"
            self._send(200, file.read_bytes(), kind, cache=cache)

        def _api(self, path: str) -> None:
            if path == "runs":
                snapshot = index.snapshot()
                self._json(
                    200,
                    {
                        "version": __version__,
                        "source": {
                            "kind": index.source.kind,
                            "location": index.source.location,
                        },
                        "runs": snapshot.runs,
                        "skipped": snapshot.skipped,
                        "notShown": snapshot.not_shown,
                        "error": snapshot.error,
                    },
                )
                return
            if path == "findings":
                snapshot = index.snapshot()
                self._json(200, {"findings": snapshot.findings, "error": snapshot.error})
                return
            match = _RUN_PATH.fullmatch(path)
            if match is None:
                self._error(404, "not found")
            elif match["file"]:
                self._download(match["run"], match["file"])
            else:
                body = index.read(match["run"], RECORD)
                record, summary = parse_record(body), index.summary(match["run"])
                self._json(
                    200,
                    {
                        "summary": summary,
                        "story": tell(record, summary["outcome"]),
                        "sha256": _sha256(body),
                        "report": record,
                    },
                )

        def _download(self, run: str, name: str) -> None:
            body = _pdf(index, run) if name == PDF else index.read(run, name)
            filename = f"{run.replace('/', '-')}.{name.rsplit('.', 1)[1]}"
            self._send(
                200,
                body,
                _DOWNLOAD_TYPES[name],
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )

    if sign_in is not None and sign_in.published:
        return _AnyAddressServer(port, _Handler)
    server = ThreadingHTTPServer((HOST, port), _Handler)
    server.daemon_threads = True
    return server


class _AnyAddressServer(ThreadingHTTPServer):
    """Listens on every address, IPv6 as well where the host has it."""

    daemon_threads = True

    def __init__(self, port: int, handler: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(("", port), handler, bind_and_activate=False)
        self.socket.close()
        try:
            self.socket = socket.create_server(
                ("", port), family=socket.AF_INET6, dualstack_ipv6=True
            )
        except (OSError, ValueError):
            self.socket = socket.create_server(("", port))
        self.server_address = self.socket.getsockname()[:2]


def make_health_server(index: RunIndex, port: int) -> ThreadingHTTPServer:
    """``/livez`` and ``/readyz`` for the kubelet. Ready means the store was read once."""

    class _Handler(_ReadOnlyHandler):
        def do_GET(self) -> None:
            if self.path == "/livez":
                self._json(200, {"ok": True})
            elif self.path == "/readyz":
                if not index.loaded:
                    index.snapshot()
                self._json(200 if index.loaded else 503, {"ok": index.loaded})
            else:
                self._error(404, "not found")

    return _AnyAddressServer(port, _Handler)


def report_source(args: Any) -> ReportSource:
    """The store that ``--report-dir`` or ``--bucket`` names."""
    if not args.bucket:
        return DirectorySource(args.report_dir)
    bucket = load_tool_config().reports.bucket
    if bucket is None:
        raise SourceError("--bucket needs reports.bucket in the tool config")
    return BucketSource(
        bucket.name, region=bucket.region, endpoint=bucket.endpoint, prefix=bucket.prefix
    )


def cmd_console(args: Any) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    servers: list[ThreadingHTTPServer] = []
    try:
        index = RunIndex(report_source(args))
        if args.health_port is None:
            # At a terminal, say what is wrong now. In a pod, readiness says it.
            problem = index.snapshot().error
            if problem is not None:
                raise SourceError(problem)
        else:
            servers.append(make_health_server(index, args.health_port))
        sign_in = None
        if args.sign_in:
            sign_in = SignIn(load_tool_config(), os.environ.get(CLIENT_SECRET_ENV))
        approvals = None
        if args.approvals:
            if sign_in is None:
                raise SourceError("--approvals needs --sign-in, to know who approves")
            settings = load_tool_config().approvals
            key = load_signing_key(os.environ.get(SIGNING_KEY_ENV), settings)
            approvals = Approvals(*build_api(), settings, key)
        servers.append(make_server(index, args.port, sign_in=sign_in, approvals=approvals))
    except (SourceError, ToolConfigError, OSError) as exc:
        for server in servers:
            server.server_close()
        print(f"tremor console: {exc}", file=sys.stderr)
        return 2
    print(f"Tremor console, reading {index.source.location}")
    local = f"http://localhost:{servers[-1].server_address[1]}"
    print(f"Open {sign_in.origin if sign_in else local} (Ctrl-C to stop)")
    stop = threading.Event()
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    stop.wait()
    for server in servers:
        server.shutdown()
        server.server_close()
    return 0


def add_parser(sub: Any, default_report_dir: str) -> None:
    p = sub.add_parser(
        "console",
        help="serve a web page of stored runs, findings and PDF reports on localhost",
    )
    where = p.add_mutually_exclusive_group()
    where.add_argument(
        "--report-dir",
        default=default_report_dir,
        help="directory of run reports (default: %(default)s)",
    )
    where.add_argument(
        "--bucket", action="store_true", help="read reports.bucket from the tool config instead"
    )
    p.add_argument(
        "--sign-in",
        action="store_true",
        help="ask people to sign in as console.signIn in the tool config says, so that the "
        "console can be published behind an ingress",
    )
    p.add_argument(
        "--approvals",
        action="store_true",
        help="let approvers who sign in approve the Experiments in this pod's namespace",
    )
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help="default: %(default)s")
    p.add_argument(
        "--health-port",
        type=int,
        help="also answer /livez and /readyz on this port, on every address, for Kubernetes",
    )
    p.set_defaults(func=cmd_console)
