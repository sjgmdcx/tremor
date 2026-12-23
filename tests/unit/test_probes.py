from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from tremor.probes import ProbeOutcome, Prober, ProbeTimeoutError, urllib_fetch
from tremor.schema import HttpProbe, PrometheusProbe
from tremor.symptoms import Symptom


def http_probe(**kw: object) -> HttpProbe:
    data: dict[str, object] = {"type": "http", "name": "web", "url": "http://svc/"}
    data.update(kw)
    return HttpProbe.model_validate(data)


def prom_probe(comparator: str = "<", threshold: float = 0.05) -> PrometheusProbe:
    return PrometheusProbe.model_validate(
        {
            "type": "prometheus",
            "name": "errors",
            "url": "http://prom:9090/",
            "query": 'sum(rate(x{code=~"5.."}[1m]))',
            "comparator": comparator,
            "threshold": threshold,
        }
    )


class Recorder:
    def __init__(self, status: int = 200, body: bytes = b"", exc: Exception | None = None):
        self.status, self.body, self.exc = status, body, exc
        self.calls: list[tuple[str, str, float]] = []

    def __call__(self, method: str, url: str, timeout: float) -> tuple[int, bytes]:
        self.calls.append((method, url, timeout))
        if self.exc is not None:
            raise self.exc
        return self.status, self.body


def prom_body(result_type: str, result: object, status: str = "success") -> bytes:
    return json.dumps(
        {"status": status, "data": {"resultType": result_type, "result": result}}
    ).encode()


# --- HTTP ---------------------------------------------------------------------


def test_http_passes_on_expected_status() -> None:
    fetch = Recorder(200)
    outcome = Prober(fetch).evaluate(http_probe(timeoutSeconds=2))
    assert outcome.ok
    assert fetch.calls == [("GET", "http://svc/", 2.0)]


def test_http_fails_on_other_status() -> None:
    outcome = Prober(Recorder(503)).evaluate(http_probe())
    assert not outcome.ok
    assert "503" in outcome.detail


def test_http_timeout_is_a_failure_not_a_crash() -> None:
    outcome = Prober(Recorder(exc=ProbeTimeoutError("timed out after 5s"))).evaluate(http_probe())
    assert not outcome.ok
    assert "timed out" in outcome.detail


def test_http_connection_error_is_a_failure() -> None:
    outcome = Prober(Recorder(exc=ConnectionRefusedError("refused"))).evaluate(http_probe())
    assert not outcome.ok
    assert "refused" in outcome.detail


# --- Prometheus -----------------------------------------------------------------


def test_prometheus_builds_query_url() -> None:
    fetch = Recorder(body=prom_body("vector", [{"metric": {}, "value": [1, "0.01"]}]))
    Prober(fetch).evaluate(prom_probe())
    method, url, _ = fetch.calls[0]
    parsed = urlparse(url)
    assert method == "GET"
    assert parsed.path == "/api/v1/query"
    assert parse_qs(parsed.query)["query"] == ['sum(rate(x{code=~"5.."}[1m]))']


@pytest.mark.parametrize(
    ("comparator", "threshold", "value", "ok"),
    [
        ("<", 0.05, "0.01", True),
        ("<", 0.05, "0.05", False),
        ("<=", 0.05, "0.05", True),
        (">", 2, "3", True),
        (">=", 3, "2", False),
        ("==", 3, "3", True),
    ],
)
def test_prometheus_vector_comparison(
    comparator: str, threshold: float, value: str, ok: bool
) -> None:
    body = prom_body("vector", [{"metric": {}, "value": [1, value]}])
    outcome = Prober(Recorder(body=body)).evaluate(prom_probe(comparator, threshold))
    assert outcome.ok is ok
    assert value in outcome.detail


def test_prometheus_scalar_result() -> None:
    outcome = Prober(Recorder(body=prom_body("scalar", [1, "0.0"]))).evaluate(prom_probe())
    assert outcome.ok


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (prom_body("vector", []), "no data"),
        (
            prom_body("vector", [{"value": [1, "0"]}, {"value": [1, "0"]}]),
            "2 series",
        ),
        (prom_body("vector", [], status="error"), "error"),
        (prom_body("vector", [{"value": [1, "NaN"]}]), "NaN"),
        (prom_body("matrix", [{"values": [[1, "0"]]}]), "matrix"),
        (b"<html>not json</html>", "JSON"),
    ],
)
def test_prometheus_bad_results_fail(body: bytes, fragment: str) -> None:
    outcome = Prober(Recorder(body=body)).evaluate(prom_probe())
    assert not outcome.ok
    assert fragment in outcome.detail


def test_prometheus_http_error_fails() -> None:
    outcome = Prober(Recorder(status=500, body=b"boom")).evaluate(prom_probe())
    assert not outcome.ok
    assert "500" in outcome.detail


def test_prometheus_timeout_fails() -> None:
    outcome = Prober(Recorder(exc=ProbeTimeoutError("timed out after 5s"))).evaluate(prom_probe())
    assert not outcome.ok
    assert "timed out" in outcome.detail


# --- real HTTP fetch against a local server -------------------------------------


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.startswith("/slow"):
            time.sleep(1.0)
        code = 503 if self.path.startswith("/down") else 200
        self.send_response(code)
        self.end_headers()
        self.wfile.write(b"hello")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_urllib_fetch_ok(server: str) -> None:
    assert urllib_fetch("GET", f"{server}/", 2.0) == (200, b"hello")


def test_urllib_fetch_returns_error_status(server: str) -> None:
    status, _ = urllib_fetch("GET", f"{server}/down", 2.0)
    assert status == 503


def test_urllib_fetch_timeout(server: str) -> None:
    with pytest.raises(ProbeTimeoutError):
        urllib_fetch("GET", f"{server}/slow", 0.2)


def test_urllib_fetch_rejects_non_http_scheme() -> None:
    with pytest.raises(ValueError, match="scheme"):
        urllib_fetch("GET", "file:///etc/passwd", 1.0)


# --- redirects ----------------------------------------------------------------


def test_http_fetch_does_not_follow_redirects() -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from tremor.probes import urllib_fetch

    class Redirect(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/")
            self.end_headers()

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Redirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, _ = urllib_fetch("GET", f"http://127.0.0.1:{server.server_port}/", 2.0)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert status == 302


# --- symptom classification ---------------------------------------------------


def test_successful_probe_has_no_symptom() -> None:
    assert Prober(Recorder(200)).evaluate(http_probe()).symptom is None


def test_http_symptoms() -> None:
    assert Prober(Recorder(503)).evaluate(http_probe()).symptom is Symptom.PROBE_HTTP_STATUS
    timeout = Prober(Recorder(exc=ProbeTimeoutError("timed out after 5s")))
    assert timeout.evaluate(http_probe()).symptom is Symptom.PROBE_TIMEOUT
    refused = Prober(Recorder(exc=ConnectionRefusedError("refused")))
    assert refused.evaluate(http_probe()).symptom is Symptom.PROBE_CONNECTION_ERROR


def test_prometheus_symptoms() -> None:
    breach = prom_body("vector", [{"metric": {}, "value": [1, "0.9"]}])
    assert (
        Prober(Recorder(body=breach)).evaluate(prom_probe()).symptom is Symptom.PROMETHEUS_THRESHOLD
    )
    for body in (
        prom_body("vector", []),
        prom_body("vector", [{"value": [1, "NaN"]}]),
        prom_body("vector", [], status="error"),
        b"<html>not json</html>",
    ):
        assert (
            Prober(Recorder(body=body)).evaluate(prom_probe()).symptom
            is Symptom.PROBE_INVALID_RESULT
        )
    assert Prober(Recorder(status=500)).evaluate(prom_probe()).symptom is Symptom.PROBE_HTTP_STATUS


# --- Prometheus range queries ---------------------------------------------------


def burn_probe(comparator: str = "<", threshold: float = 14.4, **window: object) -> PrometheusProbe:
    return PrometheusProbe.model_validate(
        {
            "type": "prometheus",
            "name": "burn",
            "url": "http://prom:9090/",
            "query": "burn_rate",
            "comparator": comparator,
            "threshold": threshold,
            "range": {"window": "1m", "step": "15s", **window},
        }
    )


def matrix(*values: str) -> bytes:
    return prom_body("matrix", [{"metric": {}, "values": [[n, v] for n, v in enumerate(values)]}])


def range_outcome(body: bytes, probe: PrometheusProbe) -> ProbeOutcome:
    return Prober(Recorder(body=body), now=lambda: 1_000_000.4).evaluate(probe)


def test_a_range_asks_for_the_window_up_to_now() -> None:
    fetch = Recorder(body=matrix("1", "1", "1", "1", "1"))
    assert Prober(fetch, now=lambda: 1_000_000.4).evaluate(burn_probe()).ok
    parsed = urlparse(fetch.calls[0][1])
    assert parsed.path == "/api/v1/query_range"
    assert parse_qs(parsed.query) == {
        "query": ["burn_rate"],
        "start": ["999940"],
        "end": ["1000000"],
        "step": ["15"],
    }


@pytest.mark.parametrize(
    ("comparator", "threshold", "ok", "detail"),
    [
        ("<", 14.4, False, "value 20 not < 14.4 (worst of 5 samples over 60s)"),
        ("<=", 20, True, "value 20 <= 20 (worst of 5 samples over 60s)"),
        (">", 1, False, "value 1 not > 1 (worst of 5 samples over 60s)"),
        (">=", 1, True, "value 1 >= 1 (worst of 5 samples over 60s)"),
        ("==", 1, False, "value 20 not == 1 (worst of 5 samples over 60s)"),
    ],
)
def test_by_default_every_sample_must_pass(
    comparator: str, threshold: float, ok: bool, detail: str
) -> None:
    outcome = range_outcome(matrix("1", "2", "20", "2", "1"), burn_probe(comparator, threshold))
    assert (outcome.ok, outcome.detail) == (ok, detail)
    assert outcome.symptom is (None if ok else Symptom.PROMETHEUS_THRESHOLD)


def test_the_average_lets_a_short_spike_through() -> None:
    outcome = range_outcome(matrix("1", "2", "20", "2", "0"), burn_probe(reduce="average"))
    assert outcome.ok
    assert outcome.detail == "value 5 < 14.4 (average of 5 samples over 60s)"


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        (matrix("1", "1", "1"), "3 of 5 samples"),
        (matrix("1", "1", "NaN", "1", "1"), "NaN"),
        (prom_body("matrix", []), "no data"),
        (prom_body("matrix", [{"values": []}, {"values": []}]), "2 series"),
        (prom_body("vector", [{"value": [1, "0"]}]), "vector"),
        (prom_body("matrix", [{"values": "x"}]), "cannot read"),
        (prom_body("matrix", [{"metric": {}}]), "cannot read"),
    ],
)
def test_a_range_with_gaps_or_no_single_answer_fails(body: bytes, fragment: str) -> None:
    outcome = range_outcome(body, burn_probe())
    assert not outcome.ok
    assert fragment in outcome.detail
    assert outcome.symptom is Symptom.PROBE_INVALID_RESULT
