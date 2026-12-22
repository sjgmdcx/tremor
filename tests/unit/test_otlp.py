"""OpenTelemetry export: spans and log records per run phase, over OTLP/HTTP JSON."""

from __future__ import annotations

import json
import threading
import time
from typing import Any

import pytest
from tremor.otlp import HEADERS_ENV, OtlpError, RunTrace, exporter_headers

from tremor.killswitch import HaltFlag
from tremor.runner import RunResult, run_experiment
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber


class Collector:
    """Records OTLP requests. ``status`` answers them."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.requests: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        self.requests.append((url, json.loads(body), headers))
        return self.status

    def spans(self) -> dict[str, dict[str, Any]]:
        found = [
            span
            for url, body, _ in self.requests
            if url.endswith("/v1/traces")
            for span in body["resourceSpans"][0]["scopeSpans"][0]["spans"]
        ]
        assert len({s["name"] for s in found}) == len(found)
        return {s["name"]: s for s in found}

    def logs(self) -> list[dict[str, Any]]:
        return [
            record
            for url, body, _ in self.requests
            if url.endswith("/v1/logs")
            for record in body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
        ]


def _attrs(item: dict[str, Any]) -> dict[str, Any]:
    return {a["key"]: next(iter(a["value"].values())) for a in item["attributes"]}


@pytest.fixture
def experiment(valid_yaml: str) -> Experiment:
    return parse_experiment(valid_yaml)


def _run(
    experiment: Experiment,
    collector: Collector,
    *,
    engine: FakeEngine | None = None,
    prober: FakeProber | None = None,
    **kw: Any,
) -> tuple[RunResult, str | None]:
    trace = RunTrace("http://otel:4318/", experiment, "run1", post=collector, sleep=lambda _: None)
    clock = FakeClock()
    result = run_experiment(
        experiment,
        engine or FakeEngine(),
        prober=prober or FakeProber(),
        sleep=clock.sleep,
        clock=clock,
        run_id="run1",
        observers=[trace],
        on_result=trace.probe,
        **kw,
    )
    trace.finish(result)
    return result, trace.close(5)


def test_a_run_is_one_trace_with_a_span_per_phase(experiment: Experiment) -> None:
    collector = Collector()
    _, problem = _run(experiment, collector)
    assert problem is None
    spans = collector.spans()
    assert set(spans) == {
        "tremor.run",
        "tremor.steady-state",
        "tremor.inject",
        "tremor.hold",
        "tremor.restore",
        "tremor.verify",
    }
    root = spans["tremor.run"]
    assert "parentSpanId" not in root
    assert len(root["traceId"]) == 32
    assert len(root["spanId"]) == 16
    for name, span in spans.items():
        assert span["traceId"] == root["traceId"]
        assert int(span["startTimeUnixNano"]) <= int(span["endTimeUnixNano"])
        if name != "tremor.run":
            assert span["parentSpanId"] == root["spanId"]
    attrs = _attrs(root)
    assert attrs["tremor.experiment"] == "demo-survives-pod-loss"
    assert attrs["tremor.run.id"] == "run1"
    assert attrs["tremor.verdict"] == "held"
    assert attrs["tremor.fault.type"] == "pod-delete"
    assert root["status"] == {}


def test_an_aborted_run_marks_the_run_and_the_hold_as_errors(experiment: Experiment) -> None:
    collector = Collector()
    prober = FakeProber(script={"demo-responds": [True, True, False, False]})
    _run(experiment, collector, prober=prober)
    spans = collector.spans()
    assert "tremor.halt" in spans
    assert spans["tremor.hold"]["status"]["code"] == 2
    assert spans["tremor.run"]["status"]["code"] == 2
    assert spans["tremor.restore"]["status"] == {}
    assert _attrs(spans["tremor.run"])["tremor.abort.cause"] == "probe"


def test_failures_are_marked_on_the_phase_that_failed(experiment: Experiment) -> None:
    collector = Collector()
    _run(experiment, collector, engine=FakeEngine(fail_inject=True))
    assert collector.spans()["tremor.inject"]["status"]["code"] == 2
    collector = Collector()
    _run(experiment, collector, engine=FakeEngine(restore_ok=False))
    assert collector.spans()["tremor.restore"]["status"]["code"] == 2
    collector = Collector()
    _run(experiment, collector, prober=FakeProber(script={"demo-responds": [False]}))
    spans = collector.spans()
    assert set(spans) == {"tremor.run", "tremor.steady-state"}
    assert spans["tremor.steady-state"]["status"]["code"] == 2


def test_the_kill_switch_ends_the_hold_without_a_verdict(experiment: Experiment) -> None:
    class On:
        location = "memory"

        def read(self) -> HaltFlag | None:
            return HaltFlag(reason="incident", by="alice")

    collector = Collector()
    result, _ = _run(experiment, collector, kill_switch=On())
    assert result.abort_cause == "kill-switch"
    assert _attrs(collector.spans()["tremor.run"])["tremor.verdict"] == "inconclusive"


def test_log_records_belong_to_their_phase(experiment: Experiment) -> None:
    collector = Collector()
    prober = FakeProber(script={"demo-responds": [True, True, False, True]})
    _run(experiment, collector, prober=prober)
    spans, logs = collector.spans(), collector.logs()
    bodies = [r["body"]["stringValue"] for r in logs]
    assert bodies[0] == "phase steady-state started"
    assert "injected pod-delete into demo-a" in bodies
    assert bodies[-1] == "run ended: completed, verdict refuted"
    (failed,) = [r for r in logs if "probe" in r["body"]["stringValue"]]
    assert failed["severityText"] == "WARN"
    assert failed["spanId"] == spans["tremor.hold"]["spanId"]
    assert _attrs(failed)["tremor.probe.name"] == "demo-responds"
    assert {r["traceId"] for r in logs} == {spans["tremor.run"]["traceId"]}


def test_nothing_internal_leaves_in_telemetry(experiment: Experiment) -> None:
    """The same rule as the sinks: probe URLs and detail and error text stay in the report."""
    collector = Collector()
    prober = FakeProber(raise_for={"demo-responds"})
    result, _ = _run(experiment, collector, prober=prober)
    sent = json.dumps([body for _, body, _ in collector.requests])
    assert "127.0.0.1" not in sent
    assert "prometheus.monitoring" not in sent
    for r in result.probe_results:
        if not r.ok:
            assert r.detail not in sent
    collector = Collector()
    result, _ = _run(experiment, collector, engine=FakeEngine(fail_inject=True))
    assert result.error
    assert result.error not in json.dumps([body for _, body, _ in collector.requests])


def test_requests_name_the_service_and_send_json(experiment: Experiment) -> None:
    collector = Collector()
    trace = RunTrace(
        "https://otel.example",
        experiment,
        "run1",
        headers={"api-key": "x"},
        resource={"deployment.environment.name": "staging"},
        post=collector,
        sleep=lambda _: None,
    )
    trace.phase("steady-state")
    trace.close(5)
    ((url, body, headers),) = collector.requests
    assert url == "https://otel.example/v1/logs"
    assert headers["Content-Type"] == "application/json"
    assert headers["api-key"] == "x"
    resource = _attrs(body["resourceLogs"][0]["resource"])
    assert resource["service.name"] == "tremor"
    assert resource["deployment.environment.name"] == "staging"


def test_a_failing_collector_never_changes_the_run(experiment: Experiment) -> None:
    result, problem = _run(experiment, Collector(status=503))
    assert result.verdict.value == "held"
    assert problem is not None
    assert "503" in problem


def test_a_hanging_collector_holds_the_run_up_only_until_the_limit(experiment: Experiment) -> None:
    release = threading.Event()

    def hang(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        release.wait(10)
        return 200

    trace = RunTrace("http://otel:4318", experiment, "run1", post=hang)
    before = time.monotonic()
    trace.phase("steady-state")
    trace.phase("inject")
    problem = trace.close(0.2)
    took = time.monotonic() - before
    release.set()
    assert took < 2
    assert problem is not None
    assert "not sent" in problem


def test_headers_come_from_the_standard_variable() -> None:
    env = {HEADERS_ENV: "api-key=s3cret,authorization=Bearer%20abc"}
    assert exporter_headers("https://o.example", env) == {
        "api-key": "s3cret",
        "authorization": "Bearer abc",
    }
    assert exporter_headers("http://otel:4318", {}) == {}


@pytest.mark.parametrize("value", ["no-equals", "=x", "bad name=x", "a=b%0d%0aInjected: 1"])
def test_malformed_headers_are_refused_without_printing_them(value: str) -> None:
    with pytest.raises(OtlpError) as err:
        exporter_headers("https://o.example", {HEADERS_ENV: value})
    assert value not in str(err.value)


def test_a_credential_is_never_sent_in_clear() -> None:
    with pytest.raises(OtlpError, match="https"):
        exporter_headers("http://otel:4318", {HEADERS_ENV: "api-key=x"})
