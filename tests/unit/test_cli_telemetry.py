"""``tremor run`` writes Events and exports telemetry as the tool config says."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tremor import cli

from .fakes import FakeClock, FakeEngine, FakeProber
from .test_events import FakeEventApi
from .test_otlp import Collector


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> FakeEventApi:
    clock = FakeClock()
    api = FakeEventApi()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    monkeypatch.setattr(cli, "build_engine", lambda *a, **k: FakeEngine())
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    monkeypatch.setattr(cli, "build_event_apis", lambda context: (api, api))
    return api


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(path))


def _run(experiment_file: Path, tmp_path: Path, *extra: str) -> int:
    return cli.main(
        ["run", str(experiment_file), "--yes", "--report-dir", str(tmp_path / "r"), *extra]
    )


def test_events_are_written_unless_turned_off(
    api: FakeEventApi, experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _run(experiment_file, tmp_path) == 0
    assert [e["reason"] for _, e in api.events] == ["ChaosInjected", "ChaosRestored"]
    api.events.clear()
    _config(tmp_path, monkeypatch, "telemetry: {events: false}\n")
    assert _run(experiment_file, tmp_path) == 0
    assert api.events == []


def test_the_run_id_matches_the_report(
    api: FakeEventApi, experiment_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(experiment_file, tmp_path, "--json") == 0
    run_id = json.loads(capsys.readouterr().out)["runId"]
    assert f"run {run_id} " in api.events[0][1]["message"]


def test_refused_events_do_not_fail_the_run(
    api: FakeEventApi, experiment_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    api.forbid = True
    assert _run(experiment_file, tmp_path) == 0
    assert "Kubernetes Events: 2 of 2 not written: 403 Forbidden" in capsys.readouterr().err


def test_a_client_that_cannot_be_built_does_not_fail_the_run(
    api: FakeEventApi,
    experiment_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def broken(context: str | None) -> Any:
        raise RuntimeError("no kubeconfig")

    monkeypatch.setattr(cli, "build_event_apis", broken)
    assert _run(experiment_file, tmp_path) == 0
    assert "Kubernetes Events: none written: no kubeconfig" in capsys.readouterr().err


def test_traces_go_to_the_configured_collector(
    api: FakeEventApi, experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    collector = Collector()
    monkeypatch.setattr("tremor.otlp._post", collector)
    _config(
        tmp_path,
        monkeypatch,
        "telemetry:\n  otlp:\n    endpoint: http://otel:4318\n"
        "    resourceAttributes: {k8s.cluster.name: staging}\n",
    )
    assert _run(experiment_file, tmp_path) == 0
    assert "tremor.run" in collector.spans()
    resource = collector.requests[0][1]["resourceLogs"][0]["resource"]["attributes"]
    assert {"key": "k8s.cluster.name", "value": {"stringValue": "staging"}} in resource


def test_a_credential_for_a_plain_http_collector_is_refused_before_the_run(
    api: FakeEventApi,
    experiment_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _config(tmp_path, monkeypatch, "telemetry: {otlp: {endpoint: 'http://otel:4318'}}\n")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "api-key=s3cret")
    assert _run(experiment_file, tmp_path) == 2
    err = capsys.readouterr().err
    assert "nothing was run" in err
    assert "s3cret" not in err
    assert api.events == []
