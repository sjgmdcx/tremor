"""Streamable HTTP transport for the MCP server: guard rails, sessions and the spec's codes."""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tremor import cli, https, mcp_http
from tremor.mcp_http import (
    MIN_TOKEN_LENGTH,
    TOKEN_ENV,
    HTTPConfigError,
    HTTPSettings,
    SessionStore,
    check_settings,
    is_loopback,
    make_http_server,
)
from tremor.mcp_server import READ_TOOLS, MCPServer

from .console_records import result, store

needs_openssl = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
TOKEN = "t" * MIN_TOKEN_LENGTH
LATEST = "2025-11-25"


def _settings(**overrides: Any) -> HTTPSettings:
    values: dict[str, Any] = {"host": "127.0.0.1", "port": 0, "token": TOKEN}
    values.update(overrides)
    return HTTPSettings(**values)


@pytest.fixture
def mcp(tmp_path: Path) -> MCPServer:
    return MCPServer(
        report_dir=tmp_path / "reports",
        findings_dir=tmp_path / "tremor-findings",
        approvals_dir=tmp_path / "tremor-approvals",
        experiments_dir=tmp_path,
        confirm_dir=tmp_path / "confirm",
        allowed_contexts=["kind-tremor"],
        read_only=True,
    )


@pytest.fixture
def port(mcp: MCPServer) -> Iterator[int]:
    server = make_http_server(mcp, _settings())
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


def _headers(**extra: str) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    headers.update(extra)
    return {k: v for k, v in headers.items() if v != ""}


def _request(
    port: int,
    method: str,
    body: Any = None,
    headers: dict[str, str] | None = None,
    path: str = "/mcp",
    raw: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
    conn.request(method, path, body=data, headers=headers if headers is not None else _headers())
    resp = conn.getresponse()
    payload = resp.read()
    found = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return resp.status, found, payload


def _initialize(port: int, version: str = LATEST) -> tuple[str, dict[str, Any]]:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "t"}},
    }
    status, headers, payload = _request(port, "POST", body)
    assert status == 200
    assert headers["content-type"].startswith("application/json")
    return headers["mcp-session-id"], json.loads(payload)


def _session_headers(session: str, **extra: str) -> dict[str, str]:
    return _headers(**{"Mcp-Session-Id": session, "MCP-Protocol-Version": LATEST, **extra})


# Settings and guard rails


def test_loopback_detection() -> None:
    for host in ("127.0.0.1", "127.0.0.2", "::1", "localhost"):
        assert is_loopback(host)
    for host in ("0.0.0.0", "::", "10.0.0.5", "example.com", ""):  # noqa: S104
        assert not is_loopback(host)


def test_settings_need_a_token() -> None:
    with pytest.raises(HTTPConfigError, match=TOKEN_ENV):
        check_settings(_settings(token=None))
    with pytest.raises(HTTPConfigError, match=TOKEN_ENV):
        check_settings(_settings(token=""))


def test_settings_refuse_a_short_token() -> None:
    with pytest.raises(HTTPConfigError, match=str(MIN_TOKEN_LENGTH)):
        check_settings(_settings(token="x" * (MIN_TOKEN_LENGTH - 1)))


def test_loopback_bind_with_token_is_accepted() -> None:
    check_settings(_settings())


def test_non_loopback_bind_needs_the_explicit_flag() -> None:
    with pytest.raises(HTTPConfigError, match="--allow-remote"):
        check_settings(_settings(host="0.0.0.0"))  # noqa: S104


def test_non_loopback_bind_needs_tls(tmp_path: Path) -> None:
    with pytest.raises(HTTPConfigError, match="--tls-cert"):
        check_settings(_settings(host="0.0.0.0", allow_remote=True))  # noqa: S104


def test_tls_needs_both_cert_and_key(tmp_path: Path) -> None:
    with pytest.raises(HTTPConfigError, match="together"):
        check_settings(_settings(tls_cert=str(tmp_path / "c.pem")))


def test_remote_bind_with_flag_token_and_tls_is_accepted(tmp_path: Path) -> None:
    check_settings(
        _settings(
            host="0.0.0.0",  # noqa: S104
            allow_remote=True,
            tls_cert=str(tmp_path / "c.pem"),
            tls_key=str(tmp_path / "k.pem"),
        )
    )


def test_the_newline_a_token_file_ends_with_is_not_part_of_the_token(mcp: MCPServer) -> None:
    """kubectl create secret --from-file keeps it, and no client can send one."""
    with _serving(make_http_server(mcp, _settings(token=f"{TOKEN}\n"))) as p:
        _initialize(p)
    with pytest.raises(HTTPConfigError, match="at least"):
        check_settings(_settings(token="t" * (MIN_TOKEN_LENGTH - 1) + "\n"))


def test_make_http_server_checks_settings(mcp: MCPServer) -> None:
    with pytest.raises(HTTPConfigError):
        make_http_server(mcp, _settings(token=None))


def test_make_http_server_refuses_a_server_with_the_run_tool(tmp_path: Path) -> None:
    full = MCPServer(
        report_dir=tmp_path / "r",
        findings_dir=tmp_path / "f",
        approvals_dir=tmp_path / "a",
        experiments_dir=tmp_path,
    )
    with pytest.raises(HTTPConfigError, match="read-only"):
        make_http_server(full, _settings())


# Authentication, Host and Origin


def test_missing_token_is_refused(port: int) -> None:
    status, headers, _ = _request(port, "POST", {"jsonrpc": "2.0"}, _headers(Authorization=""))
    assert status == 401
    assert headers["www-authenticate"].startswith("Bearer")


def test_wrong_token_is_refused(port: int) -> None:
    bad = _headers(Authorization="Bearer " + "u" * MIN_TOKEN_LENGTH)
    status, _, _ = _request(port, "POST", {"jsonrpc": "2.0"}, bad)
    assert status == 401


def test_non_bearer_scheme_is_refused(port: int) -> None:
    status, _, _ = _request(port, "POST", {"jsonrpc": "2.0"}, _headers(Authorization=TOKEN))
    assert status == 401


def test_get_and_delete_also_need_the_token(port: int) -> None:
    for method in ("GET", "DELETE"):
        status, _, _ = _request(port, method, headers={"Accept": "text/event-stream"})
        assert status == 401


def test_foreign_host_header_is_refused(port: int) -> None:
    status, _, _ = _request(port, "POST", {"jsonrpc": "2.0"}, _headers(Host="evil.example"))
    assert status == 403


def test_localhost_host_header_is_accepted(port: int) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    status, _, _ = _request(port, "POST", body, _headers(Host=f"localhost:{port}"))
    assert status == 200


def test_browser_origin_is_refused_by_default(port: int) -> None:
    headers = _headers(Origin="https://evil.example")
    status, _, payload = _request(port, "POST", {"jsonrpc": "2.0"}, headers)
    assert status == 403
    assert "id" not in json.loads(payload) or json.loads(payload)["id"] is None


def test_allowed_origin_is_accepted(mcp: MCPServer) -> None:
    server = make_http_server(mcp, _settings(allowed_origins=("https://console.example",)))
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        p = int(server.server_address[1])
        body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        ok, _, _ = _request(p, "POST", body, _headers(Origin="https://console.example"))
        bad, _, _ = _request(p, "POST", body, _headers(Origin="https://other.example"))
    finally:
        server.shutdown()
        server.server_close()
    assert ok == 200
    assert bad == 403


def test_origin_is_checked_before_the_token(port: int) -> None:
    headers = _headers(Origin="https://evil.example", Authorization="")
    status, _, _ = _request(port, "POST", {"jsonrpc": "2.0"}, headers)
    assert status == 403


# Endpoint, methods and bodies


def test_other_paths_are_not_found(port: int) -> None:
    status, _, _ = _request(port, "POST", {"jsonrpc": "2.0"}, path="/")
    assert status == 404


def test_get_has_no_stream(port: int) -> None:
    session, _ = _initialize(port)
    status, headers, _ = _request(port, "GET", headers=_session_headers(session))
    assert status == 405
    assert "POST" in headers["allow"]


def test_wrong_content_type_is_refused(port: int) -> None:
    headers = _headers(**{"Content-Type": "text/plain"})
    status, _, _ = _request(port, "POST", {"jsonrpc": "2.0"}, headers)
    assert status == 415


def test_accept_without_json_is_refused(port: int) -> None:
    headers = _headers(Accept="text/html")
    status, _, _ = _request(port, "POST", {"jsonrpc": "2.0"}, headers)
    assert status == 406


def test_body_too_large_is_refused(port: int) -> None:
    status, _, _ = _request(port, "POST", raw=b" " * (1024 * 1024 + 1))
    assert status == 413


def test_parse_error_is_400_with_jsonrpc_error(port: int) -> None:
    status, _, payload = _request(port, "POST", raw=b"{not json")
    assert status == 400
    assert json.loads(payload)["error"]["code"] == -32700


def test_batches_are_refused(port: int) -> None:
    batch = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}]
    status, _, payload = _request(port, "POST", batch)
    assert status == 400
    assert json.loads(payload)["error"]["code"] == -32600


# Sessions and protocol version


def test_initialize_returns_a_session_and_negotiates_the_version(port: int) -> None:
    session, reply = _initialize(port)
    assert len(session) >= 32
    assert all(0x21 <= ord(ch) <= 0x7E for ch in session)
    assert reply["result"]["protocolVersion"] == LATEST
    assert reply["result"]["serverInfo"]["name"] == "tremor"


def test_unknown_requested_version_gets_the_latest(port: int) -> None:
    _, reply = _initialize(port, version="1999-01-01")
    assert reply["result"]["protocolVersion"] == LATEST


def test_older_supported_version_is_echoed(port: int) -> None:
    _, reply = _initialize(port, version="2025-03-26")
    assert reply["result"]["protocolVersion"] == "2025-03-26"


def test_each_initialize_gets_its_own_session(port: int) -> None:
    first, _ = _initialize(port)
    second, _ = _initialize(port)
    assert first != second


def test_request_without_session_is_400(port: int) -> None:
    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    status, _, _ = _request(port, "POST", body)
    assert status == 400


def test_request_with_unknown_session_is_404(port: int) -> None:
    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    status, _, _ = _request(port, "POST", body, _session_headers("nope-" + "x" * 40))
    assert status == 404


def test_unsupported_protocol_version_header_is_400(port: int) -> None:
    session, _ = _initialize(port)
    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    headers = _session_headers(session, **{"MCP-Protocol-Version": "1999-01-01"})
    status, _, _ = _request(port, "POST", body, headers)
    assert status == 400


def test_missing_protocol_version_header_is_accepted(port: int) -> None:
    session, _ = _initialize(port)
    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    headers = _headers(**{"Mcp-Session-Id": session})
    status, _, _ = _request(port, "POST", body, headers)
    assert status == 200


def test_notification_gets_202_and_no_body(port: int) -> None:
    session, _ = _initialize(port)
    body = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    status, _, payload = _request(port, "POST", body, _session_headers(session))
    assert status == 202
    assert payload == b""


def test_client_response_gets_202(port: int) -> None:
    session, _ = _initialize(port)
    body = {"jsonrpc": "2.0", "id": 9, "result": {}}
    status, _, payload = _request(port, "POST", body, _session_headers(session))
    assert status == 202
    assert payload == b""


def test_delete_ends_the_session(port: int) -> None:
    session, _ = _initialize(port)
    status, _, _ = _request(port, "DELETE", headers=_session_headers(session))
    assert status == 204
    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    status, _, _ = _request(port, "POST", body, _session_headers(session))
    assert status == 404


def test_delete_unknown_session_is_404(port: int) -> None:
    status, _, _ = _request(port, "DELETE", headers=_session_headers("x" * 43))
    assert status == 404


def test_session_store_expires_idle_sessions() -> None:
    now = [0.0]
    store = SessionStore(idle_seconds=60, max_sessions=4, clock=lambda: now[0])
    sid = store.create(LATEST)
    assert sid is not None
    now[0] = 59.0
    assert store.get(sid) == LATEST
    now[0] = 59.0 + 61.0
    assert store.get(sid) is None


def test_session_store_refuses_when_full_of_live_sessions() -> None:
    now = [0.0]
    store = SessionStore(idle_seconds=60, max_sessions=2, clock=lambda: now[0])
    store.create(LATEST)
    store.create(LATEST)
    assert store.create(LATEST) is None
    now[0] = 61.0
    assert store.create(LATEST) is not None


def test_a_full_store_drops_the_session_unused_longest() -> None:
    """Clients that never send DELETE must not lock everyone out for an hour."""
    now = [0.0]
    store = SessionStore(idle_seconds=3600, max_sessions=2, clock=lambda: now[0])
    first, second = store.create(LATEST), store.create(LATEST)
    assert first is not None
    assert second is not None
    now[0] = 90.0
    assert store.get(first) == LATEST
    third = store.create(LATEST)
    assert third is not None
    assert store.get(second) is None
    assert store.get(first) == store.get(third) == LATEST


# Tools over HTTP: read tools only


def test_tools_list_over_http_has_read_tools_only(port: int) -> None:
    session, _ = _initialize(port)
    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    status, _, payload = _request(port, "POST", body, _session_headers(session))
    assert status == 200
    names = {t["name"] for t in json.loads(payload)["result"]["tools"]}
    assert names == set(READ_TOOLS)


def test_run_tool_is_refused_over_http(port: int, tmp_path: Path) -> None:
    session, _ = _initialize(port)
    body = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {
            "name": "run_approved",
            "arguments": {"file": "x.tremor.yaml", "context": "kind-tremor", "token": "abc"},
        },
    }
    status, _, payload = _request(port, "POST", body, _session_headers(session))
    assert status == 200
    result = json.loads(payload)["result"]
    assert result["isError"] is True
    assert "not available" in json.loads(result["content"][0]["text"])["error"]


def test_read_tool_works_over_http(port: int) -> None:
    session, _ = _initialize(port)
    body = {
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {"name": "list_experiments", "arguments": {}},
    }
    status, headers, payload = _request(port, "POST", body, _session_headers(session))
    assert status == 200
    assert headers["content-type"].startswith("application/json")
    reply = json.loads(payload)
    assert reply["id"] == 4
    assert reply["result"]["isError"] is False


# TLS


def _make_cert(cert: Path, key: Path, name: str = "localhost") -> None:
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            f"/CN={name}",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )


@contextlib.contextmanager
def _serving(server: ThreadingHTTPServer) -> Iterator[int]:
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    )
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


@needs_openssl
def test_tls_serves_https(mcp: MCPServer, tmp_path: Path) -> None:
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    _make_cert(cert, key)
    with _serving(make_http_server(mcp, _settings(tls_cert=str(cert), tls_key=str(key)))) as p:
        context = ssl.create_default_context(cafile=str(cert))
        context.check_hostname = False
        conn = http.client.HTTPSConnection("127.0.0.1", p, timeout=5, context=context)
        body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        conn.request("POST", "/mcp", body=json.dumps(body), headers=_headers())
        status = conn.getresponse().status
        conn.close()
    assert status == 200


@needs_openssl
def test_a_renewed_certificate_is_served_without_a_restart(
    mcp: MCPServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(https, "CERT_CHECK_SECONDS", 0.0)
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    _make_cert(cert, key)

    def served(port: int) -> str:
        return ssl.get_server_certificate(("127.0.0.1", port), timeout=5)

    with _serving(make_http_server(mcp, _settings(tls_cert=str(cert), tls_key=str(key)))) as p:
        first = served(p)
        # Half a renewal must not break what works.
        cert.write_text("not a certificate", encoding="utf-8")
        time.sleep(0.1)
        assert served(p) == first
        _make_cert(cert, key, "renewed")
        deadline = time.monotonic() + 5
        while served(p) == first:
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert served(p).strip() == cert.read_text(encoding="utf-8").strip()


@needs_openssl
def test_a_failed_handshake_leaves_no_traceback(
    mcp: MCPServer, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    _make_cert(cert, key)
    with _serving(make_http_server(mcp, _settings(tls_cert=str(cert), tls_key=str(key)))) as p:
        with socket.create_connection(("127.0.0.1", p), timeout=5) as plain:
            plain.sendall(b"GET /mcp HTTP/1.1\r\n\r\n")
            plain.recv(100)
        time.sleep(0.1)
    assert "Traceback" not in capfd.readouterr().err


@pytest.mark.skipif(not socket.has_dualstack_ipv6(), reason="needs IPv6")
def test_the_ipv6_wildcard_takes_ipv4_too(
    mcp: MCPServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_http, "check_settings", lambda _: None)  # plain HTTP will do here
    with _serving(make_http_server(mcp, _settings(host="::", allowed_hosts=("localhost",)))) as p:
        assert _request(p, "GET", headers=_headers(Host="localhost"))[0] == 405


# Stdio is unchanged


def test_stdio_server_still_offers_the_run_tool(tmp_path: Path) -> None:
    full = MCPServer(
        report_dir=tmp_path / "r",
        findings_dir=tmp_path / "f",
        approvals_dir=tmp_path / "a",
        experiments_dir=tmp_path,
    )
    reply = full.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert reply is not None
    assert "run_approved" in {t["name"] for t in reply["result"]["tools"]}


def test_stdio_initialize_still_answers_2024_11_05_to_old_clients(tmp_path: Path) -> None:
    full = MCPServer(
        report_dir=tmp_path / "r",
        findings_dir=tmp_path / "f",
        approvals_dir=tmp_path / "a",
        experiments_dir=tmp_path,
    )
    msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    reply = full.handle({**msg, "params": {"protocolVersion": "2024-11-05"}})
    assert reply is not None
    assert reply["result"]["protocolVersion"] == "2024-11-05"


# CLI


def test_cli_http_refuses_without_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    assert cli.main(["mcp", "--http"]) == cli.EXIT_USAGE
    assert TOKEN_ENV in capsys.readouterr().err


def test_cli_http_refuses_remote_bind_without_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    assert cli.main(["mcp", "--http", "--host", "0.0.0.0"]) == cli.EXIT_USAGE  # noqa: S104
    assert "--allow-remote" in capsys.readouterr().err


def test_cli_http_refuses_allow_context(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    assert cli.main(["mcp", "--http", "--allow-context", "kind-tremor"]) == cli.EXIT_USAGE
    assert "stdio" in capsys.readouterr().err


def test_cli_health_port_needs_http(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["mcp", "--health-port", "9001"]) == cli.EXIT_USAGE
    assert "--health-port" in capsys.readouterr().err


@pytest.mark.parametrize("http", [[], ["--http"]])
def test_cli_bucket_needs_one_in_the_tool_config(
    http: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    assert cli.main(["mcp", "--bucket", *http]) == cli.EXIT_USAGE
    assert "reports.bucket" in capsys.readouterr().err


def test_cli_serves_reports_and_health_and_stops_on_sigterm(tmp_path: Path) -> None:
    """As the chart's pod does, where the process is PID 1 and SIGTERM has no default."""
    with socket.socket() as one, socket.socket() as two:
        one.bind(("127.0.0.1", 0))
        two.bind(("127.0.0.1", 0))
        port, health = one.getsockname()[1], two.getsockname()[1]
    run = store(tmp_path / "reports", result(refuted=True))
    command = [sys.executable, "-m", "tremor.cli", "mcp", "--http", "--reports-only"]
    command += ["--report-dir", str(tmp_path / "reports")]
    command += ["--port", str(port), "--health-port", str(health)]
    with subprocess.Popen(  # noqa: S603
        command, env={**os.environ, TOKEN_ENV: TOKEN}, stderr=subprocess.PIPE, text=True
    ) as process:
        try:
            assert process.stderr is not None
            assert "report tools" in process.stderr.readline()
            with urllib.request.urlopen(f"http://127.0.0.1:{health}/readyz", timeout=5) as ready:
                assert ready.status == 200
            session, _ = _initialize(port)
            call = {"name": "list_runs", "arguments": {}}
            body = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": call}
            _, _, payload = _request(port, "POST", body, _session_headers(session))
            text = json.loads(payload)["result"]["content"][0]["text"]
            assert json.loads(text)["runs"][0]["run"] == run.split("/")[1]
        finally:
            process.terminate()
        assert process.wait(timeout=10) == cli.EXIT_OK


def test_cli_http_options_need_http(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["mcp", "--port", "9000"]) == cli.EXIT_USAGE
    assert "--http" in capsys.readouterr().err
