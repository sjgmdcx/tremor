"""``telemetry`` in the tool config, and what ``tremor config check`` says about it."""

from __future__ import annotations

import socket
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError
from tremor.otlp import HEADERS_ENV

from tremor import runner_loop
from tremor.configcheck import check_config, render_text
from tremor.metrics import RunnerMetrics
from tremor.toolconfig import ToolConfig


def _telemetry(**sections: Any) -> Any:
    return ToolConfig.model_validate({"telemetry": sections}).telemetry


def _check(tmp_path: Path, telemetry: dict[str, Any], env: dict[str, str] | None = None) -> Any:
    path = tmp_path / "tremor.yaml"
    path.write_text(yaml.safe_dump({"telemetry": telemetry}), encoding="utf-8")
    path.chmod(0o600)
    return check_config(path, environ=env or {})


def test_only_events_are_on_by_default() -> None:
    telemetry = ToolConfig().telemetry
    assert telemetry.events is True
    assert telemetry.metrics is None
    assert telemetry.otlp is None


def test_an_empty_metrics_section_uses_the_default_port() -> None:
    assert _telemetry(metrics={}).metrics.port == 9464


@pytest.mark.parametrize("endpoint", ["http://otel-collector.monitoring:4318", "https://o.example"])
def test_collectors_inside_a_cluster_may_use_plain_http(endpoint: str) -> None:
    assert _telemetry(otlp={"endpoint": endpoint}).otlp.endpoint == endpoint


@pytest.mark.parametrize(
    "sections",
    [
        {"metrics": {"port": 80}},  # the runner is not root
        {"otlp": {}},
        {"otlp": {"endpoint": "otel-collector:4317"}},
        {"otlp": {"endpoint": "grpc://otel-collector:4317"}},
        {"otlp": {"endpoint": "https://user:pass@o.example"}},
        {"otlp": {"endpoint": "https://o.example?api-key=x"}},
        {"otlp": {"endpoint": "https://o.example", "headers": {"api-key": "x"}}},
        {"traces": {}},
    ],
)
def test_bad_settings_are_refused(sections: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _telemetry(**sections)


def test_config_check_says_what_is_on(tmp_path: Path) -> None:
    report = _check(tmp_path, {"metrics": {}, "otlp": {"endpoint": "http://otel:4318"}})
    assert report.valid
    text = render_text(report)
    assert "telemetry: metrics on port 9464, Kubernetes Events, OTLP to http://otel:4318" in text
    assert "telemetry: none" in render_text(_check(tmp_path, {"events": False}))


def test_config_check_warns_that_a_credential_would_travel_in_clear(tmp_path: Path) -> None:
    env = {HEADERS_ENV: "api-key=s3cret"}
    report = _check(tmp_path, {"otlp": {"endpoint": "http://otel:4318"}}, env)
    (warning,) = [w for w in report.warnings if w.key == "telemetry.otlp.endpoint"]
    assert HEADERS_ENV in warning.message
    assert "s3cret" not in render_text(report)
    report = _check(tmp_path, {"otlp": {"endpoint": "https://otel.example"}}, env)
    assert not [w for w in report.warnings if w.key.startswith("telemetry")]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def test_the_runner_serves_metrics_only_when_configured() -> None:
    assert runner_loop.start_metrics(ToolConfig()) == (None, None)
    port = _free_port()
    config = ToolConfig.model_validate({"telemetry": {"metrics": {"port": port}}})
    metrics, server = runner_loop.start_metrics(config)
    assert isinstance(metrics, RunnerMetrics)
    assert server is not None
    try:
        url = f"http://127.0.0.1:{port}/metrics"
        with urllib.request.urlopen(url, timeout=5) as resp:
            assert resp.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_the_example_config_documents_a_valid_telemetry_section() -> None:
    text = (Path(__file__).parents[2] / "config" / "tremor.example.yaml").read_text("utf-8")
    block = text[text.index("telemetry:") :].split("\n\n", 1)[0].splitlines()
    uncommented = "\n".join(line.removeprefix("#") for line in block)
    telemetry = ToolConfig.model_validate(yaml.safe_load(uncommented)).telemetry
    assert telemetry.metrics is not None
    assert telemetry.otlp is not None
