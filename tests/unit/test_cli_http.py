"""What an approver and a reader are told about HTTP faults."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.report import render_markdown
from tremor.runner import run_experiment
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber

DELAY = {"type": "http-delay", "delay": "2s", "percent": 50, "service": "checkout"}
ABORT = {"type": "http-abort", "status": 503, "percent": 5, "service": "checkout"}
SUMMARY = "2s delay on 50% of requests to service/checkout"


def _yaml(valid_yaml: str, fault: dict[str, Any]) -> str:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    return str(yaml.safe_dump(data))


@pytest.fixture
def http_file(tmp_path: Path, valid_yaml: str) -> Path:
    path = tmp_path / "http.yaml"
    path.write_text(_yaml(valid_yaml, DELAY), encoding="utf-8")
    return path


def test_plan_shows_the_requests_and_the_pods_watched(http_file: Path, capsys: Any) -> None:
    assert cli.main(["plan", str(http_file)]) == 0
    out = capsys.readouterr().out
    assert f"http-delay ({SUMMARY}), watching pods matching" in out
    assert "up to 1 pod" not in out

    assert cli.main(["plan", str(http_file), "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["http"] == {
        "summary": SUMMARY,
        "delay": "2s",
        "percent": 50,
        "service": "checkout",
    }


class _HttpEngine(FakeEngine):
    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Any:
        injection = super().inject(experiment, dry_run=dry_run)
        return injection.model_copy(update={"targets": ["service/checkout"]})


@pytest.mark.parametrize(
    ("fault", "done", "planned"),
    [
        (DELAY, "Delayed requests to", "Would delay requests to"),
        (ABORT, "Aborted requests to", "Would abort requests to"),
    ],
)
def test_the_report_names_the_requests(
    valid_yaml: str, fault: dict[str, Any], done: str, planned: str
) -> None:
    exp = parse_experiment(_yaml(valid_yaml, fault))
    clock = FakeClock()
    for dry_run, verb in ((False, done), (True, planned)):
        result = run_experiment(
            exp,
            _HttpEngine(),
            prober=FakeProber(),
            dry_run=dry_run,
            sleep=clock.sleep,
            clock=clock,
        )
        text = render_markdown(result)
        assert f"{verb}: `service/checkout`." in text
        assert "elete" not in text
        assert f"| Effect | {exp.fault.summary()} |" in text  # type: ignore[union-attr]
        assert "max 1 pod(s)" not in text


def test_recover_knows_both_istio_undo_steps() -> None:
    assert {"delete-virtual-service", "restore-virtual-service"} <= set(cli.build_undoers(None))
