"""The console's HTTP server: read-only, loopback only, refuses other hosts."""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tremor import cli
from tremor.console.index import RunIndex
from tremor.console.server import make_health_server, make_server
from tremor.console.sources import DirectorySource

from .console_records import result, store


class Client:
    def __init__(self, port: int) -> None:
        self.port = port

    def __call__(
        self, path: str, method: str = "GET", host: str | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, headers={"Host": host} if host else {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def json(self, path: str) -> Any:
        status, _, body = self(path)
        assert status == 200, body
        return json.loads(body)


@pytest.fixture
def static(tmp_path: Path) -> Path:
    root = tmp_path / "static"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text('<meta name="csp-nonce" content="__CSP_NONCE__">')
    (root / "assets" / "index-abc12345.js").write_text("console.log(1)")
    (root / "assets" / "licenses.md").write_text("# Licences")
    return root


@pytest.fixture
def reports(tmp_path: Path) -> Path:
    root = tmp_path / "reports"
    root.mkdir()
    return root


@pytest.fixture
def client(reports: Path, static: Path) -> Iterator[Client]:
    server = make_server(RunIndex(DirectorySource(reports), refresh_seconds=0), 0, static=static)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield Client(server.server_address[1])
    server.shutdown()
    server.server_close()


def test_runs_and_findings(client: Client, reports: Path) -> None:
    run = store(reports, result(refuted=True))
    listed = client.json("/api/v1/runs")
    assert [r["id"] for r in listed["runs"]] == [run]
    assert listed["skipped"] == []
    assert listed["error"] is None
    assert listed["source"] == {"kind": "directory", "location": str(reports)}
    assert {f["kind"] for f in client.json("/api/v1/findings")["findings"]} == {
        "refuted",
        "abort_tripped",
    }


def test_one_run_carries_the_record_and_its_checksum(client: Client, reports: Path) -> None:
    import hashlib

    run = store(reports, result())
    body = (reports / run / "report.json").read_bytes()
    detail = client.json(f"/api/v1/runs/{run}")
    assert detail["report"] == json.loads(body)
    assert detail["sha256"] == hashlib.sha256(body).hexdigest()
    assert detail["summary"]["outcome"] == "held"
    assert detail["story"]["headline"].startswith("The hypothesis held")


def test_a_record_of_another_shape_can_still_be_downloaded(client: Client, reports: Path) -> None:
    out = reports / "odd" / "20261221T100000.000000Z"
    out.mkdir(parents=True)
    (out / "report.json").write_text('{"schemaVersion": 99}')
    path = "/api/v1/runs/odd/20261221T100000.000000Z"
    assert client(path)[0] == 422
    assert client(f"{path}/report.pdf")[0] == 422
    assert client(f"{path}/report.json")[2] == b'{"schemaVersion": 99}'


@pytest.mark.parametrize(
    ("name", "content_type", "start"),
    [
        ("report.json", "application/json", b"{"),
        ("report.md", "text/markdown; charset=utf-8", b"# demo"),
        ("report.pdf", "application/pdf", b"%PDF-1."),
    ],
)
def test_reports_download_with_a_useful_name(
    client: Client, reports: Path, name: str, content_type: str, start: bytes
) -> None:
    run = store(reports, result())
    status, headers, body = client(f"/api/v1/runs/{run}/{name}")
    assert status == 200
    assert headers["Content-Type"] == content_type
    suffix = name.rsplit(".", 1)[1]
    assert headers["Content-Disposition"] == (
        f'attachment; filename="demo-20261221T100000.000000Z.{suffix}"'
    )
    assert body.startswith(start)


def test_other_paths_are_not_found(client: Client, reports: Path) -> None:
    run = store(reports, result())
    for path in (
        f"/api/v1/runs/{run}/other.txt",
        "/api/v1/runs/demo/20200101T000000.000000Z",
        "/api/v1/runs/..%2F..%2Fetc/passwd/report.json",
        "/api/v1/nothing",
        "/assets/../../reports",
        "/assets/%2e%2e/index.html",
        "/assets/missing.js",
        "/favicon.ico",
    ):
        assert client(path)[0] == 404, path


def test_the_page_has_a_strict_policy_and_a_fresh_nonce(client: Client) -> None:
    nonces = set()
    for _ in range(2):
        status, headers, body = client("/")
        assert status == 200
        policy = headers["Content-Security-Policy"]
        assert "default-src 'none'" in policy
        assert "script-src 'self'" in policy
        assert "unsafe" not in policy
        assert "frame-ancestors 'none'" in policy
        nonce = body.decode().split('content="')[1].split('"')[0]
        assert f"'nonce-{nonce}'" in policy
        nonces.add(nonce)
    assert len(nonces) == 2


def test_assets_are_cached_and_reports_are_not(client: Client, reports: Path) -> None:
    status, headers, _ = client("/assets/index-abc12345.js")
    assert status == 200
    assert headers["Content-Type"] == "text/javascript; charset=utf-8"
    assert "immutable" in headers["Cache-Control"]
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert client("/assets/licenses.md")[1]["Cache-Control"] == "no-cache"
    assert client("/api/v1/runs")[1]["Cache-Control"] == "no-store"


def test_another_host_name_is_refused(client: Client) -> None:
    """A page elsewhere can point its own name at this port (DNS rebinding)."""
    assert client("/api/v1/runs", host="evil.example")[0] == 403
    assert client("/api/v1/runs", host="localhost:9999")[0] == 200
    assert client("/api/v1/runs", host="[::1]:8080")[0] == 200


def test_nothing_can_be_written(client: Client) -> None:
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        status, headers, _ = client("/api/v1/runs", method=method)
        assert status == 405
        assert headers["Allow"] == "GET, HEAD"


def test_head_sends_no_body(client: Client) -> None:
    status, headers, body = client("/api/v1/runs", method="HEAD")
    assert status == 200
    assert int(headers["Content-Length"]) > 0
    assert body == b""


def test_it_listens_on_loopback_only(reports: Path) -> None:
    server = make_server(RunIndex(DirectorySource(reports)), 0)
    try:
        assert server.server_address[0] == "127.0.0.1"
    finally:
        server.server_close()


def test_without_a_built_page_the_api_still_works(reports: Path, tmp_path: Path) -> None:
    server = make_server(RunIndex(DirectorySource(reports)), 0, static=tmp_path / "none")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = Client(server.server_address[1])
    try:
        status, _, body = client("/")
        assert status == 503
        assert b"make console" in body
        assert client.json("/api/v1/runs")["runs"] == []
    finally:
        server.shutdown()
        server.server_close()


def test_health_says_only_whether_the_store_was_readable(tmp_path: Path) -> None:
    root = tmp_path / "reports"
    server = make_health_server(RunIndex(DirectorySource(root), refresh_seconds=0), 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = Client(server.server_address[1])
    try:
        assert client("/livez")[0] == 200
        status, _, body = client("/readyz")
        assert status == 503
        assert str(root).encode() not in body
        store(root, result())
        assert client("/readyz")[0] == 200
        # Ready once is ready for good: the page shows a later failure itself.
        root.rename(tmp_path / "gone")
        assert client("/readyz")[0] == 200
        assert client("/api/v1/runs")[0] == 404
    finally:
        server.shutdown()
        server.server_close()


def test_the_bucket_flag_needs_a_configured_bucket(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TREMOR_CONFIG", str(tmp_path / "none.yaml"))
    assert cli.main(["console", "--bucket"]) == 2
    assert "reports.bucket" in capsys.readouterr().err


def test_a_missing_report_directory_is_refused(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert cli.main(["console", "--report-dir", str(tmp_path / "none")]) == 2
    assert "does not exist" in capsys.readouterr().err
