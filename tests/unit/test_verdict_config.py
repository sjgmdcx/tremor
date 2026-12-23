"""``verdictEndpoint`` in the tool config, and who acts on it."""

from __future__ import annotations

import socket
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor import runner_loop
from tremor.configcheck import check_config, render_text
from tremor.toolconfig import ToolConfig
from tremor.verdict import TOKEN_ENV, VerdictConfigError

from .verdict_fakes import FakeVerdictStore

TOKEN = "t" * 32


def _config(**section: Any) -> ToolConfig:
    return ToolConfig.model_validate({"verdictEndpoint": section})


def _check(tmp_path: Path, env: dict[str, str]) -> Any:
    path = tmp_path / "tremor.yaml"
    path.write_text(yaml.safe_dump({"verdictEndpoint": {}}), encoding="utf-8")
    path.chmod(0o600)
    return check_config(path, environ=env)


def test_it_is_off_unless_the_section_is_there() -> None:
    assert ToolConfig().verdict_endpoint is None
    endpoint = _config().verdict_endpoint
    assert endpoint is not None
    assert endpoint.port == 9465


@pytest.mark.parametrize("section", [{"port": 80}, {"token": TOKEN}, {"host": "0.0.0.0"}])  # noqa: S104
def test_bad_settings_are_refused(section: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _config(**section)


def test_it_cannot_share_the_metrics_port() -> None:
    with pytest.raises(ValidationError, match=r"verdictEndpoint\.port"):
        ToolConfig.model_validate({"verdictEndpoint": {"port": 9464}, "telemetry": {"metrics": {}}})


def test_config_check_names_the_port_and_the_token(tmp_path: Path) -> None:
    report = _check(tmp_path, {})
    assert report.valid
    assert "verdict endpoint: port 9465" in render_text(report)
    (warning,) = [w for w in report.warnings if w.key == "verdictEndpoint"]
    assert TOKEN_ENV in warning.message
    report = _check(tmp_path, {TOKEN_ENV: TOKEN})
    assert not [w for w in report.warnings if w.key == "verdictEndpoint"]
    assert TOKEN not in render_text(report)


def test_config_check_finds_a_token_the_runner_would_refuse(tmp_path: Path) -> None:
    report = _check(tmp_path, {TOKEN_ENV: "hunter2"})
    (warning,) = [w for w in report.warnings if w.key == "verdictEndpoint"]
    assert "32" in warning.message
    assert "hunter2" not in render_text(report)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def test_the_runner_serves_it_only_when_configured() -> None:
    store = FakeVerdictStore()
    assert runner_loop.start_verdicts(ToolConfig(), lambda: store, {}) is None
    port = _free_port()
    server = runner_loop.start_verdicts(_config(port=port), lambda: store, {TOKEN_ENV: TOKEN})
    assert server is not None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/readyz", timeout=5) as resp:
            assert resp.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_the_runner_does_not_serve_it_without_a_token() -> None:
    with pytest.raises(VerdictConfigError):
        runner_loop.start_verdicts(_config(), FakeVerdictStore, {})


def test_the_example_config_documents_a_valid_section() -> None:
    text = (Path(__file__).parents[2] / "config" / "tremor.example.yaml").read_text("utf-8")
    block = text[text.index("verdictEndpoint:") :].split("\n\n", 1)[0].splitlines()
    uncommented = "\n".join(
        [block[0].replace(" {}", ""), *(b.removeprefix("#") for b in block[1:])]
    )
    assert ToolConfig.model_validate(yaml.safe_load(uncommented)).verdict_endpoint is not None
