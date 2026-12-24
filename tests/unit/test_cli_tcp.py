"""What an approver and a reader are told about TCP faults."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.console.describe import effect, limit
from tremor.engines.base import Injection
from tremor.events import TargetEvents
from tremor.report import render_markdown
from tremor.runner import run_experiment
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber
from .test_events import FakeEventApi

PROXY = {"service": "toxiproxy", "name": "redis"}
COMMON = {"percent": 50, "proxy": PROXY}
FAULTS: list[tuple[dict[str, Any], str, str]] = [
    ({"type": "tcp-latency", "latency": "2s", **COMMON}, "Slowed", "Would slow"),
    (
        {"type": "tcp-bandwidth", "rate": "1mbit", **COMMON},
        "Limited the bandwidth of",
        "Would limit the bandwidth of",
    ),
    ({"type": "tcp-timeout", **COMMON}, "Stalled", "Would stall"),
    ({"type": "tcp-reset", **COMMON}, "Reset", "Would reset"),
]
SUMMARY = "2s latency on 50% of connections through toxiproxy/redis, downstream"


def _yaml(valid_yaml: str, fault: dict[str, Any]) -> str:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    return str(yaml.safe_dump(data))


def test_plan_shows_the_connections_and_the_pods_watched(
    tmp_path: Path, valid_yaml: str, capsys: Any
) -> None:
    path = tmp_path / "tcp.yaml"
    path.write_text(_yaml(valid_yaml, FAULTS[0][0]), encoding="utf-8")
    assert cli.main(["plan", str(path)]) == 0
    out = capsys.readouterr().out
    assert f"tcp-latency ({SUMMARY}), watching pods matching" in out
    assert "up to 1 pod" not in out

    assert cli.main(["plan", str(path), "--json", "--engine", "toxiproxy"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["tcp"] == {
        "summary": SUMMARY,
        "latency": "2s",
        "percent": 50,
        "direction": "downstream",
        "proxy": {**PROXY, "apiPort": 8474},
    }
    assert (plan["engine"]["undo"], plan["engine"]["halt"]) == ("reverts", True)


class _ProxyEngine(FakeEngine):
    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Any:
        injection = super().inject(experiment, dry_run=dry_run)
        return injection.model_copy(update={"targets": ["toxiproxy/redis"]})


@pytest.mark.parametrize(("fault", "done", "planned"), FAULTS)
def test_the_report_names_the_proxy(
    valid_yaml: str, fault: dict[str, Any], done: str, planned: str
) -> None:
    exp = parse_experiment(_yaml(valid_yaml, fault))
    clock = FakeClock()
    for dry_run, verb in ((False, done), (True, planned)):
        result = run_experiment(
            exp,
            _ProxyEngine(),
            prober=FakeProber(),
            dry_run=dry_run,
            sleep=clock.sleep,
            clock=clock,
        )
        text = render_markdown(result)
        assert f"{verb} connections through: `toxiproxy/redis`." in text
        assert f"| Effect | {exp.fault.summary()} |" in text  # type: ignore[union-attr]
        assert "max 1 pod(s)" not in text


def test_the_console_names_the_connections() -> None:
    experiment = {
        "fault": FAULTS[0][0],
        "blastRadius": {"namespace": "shop", "labelSelector": "app=web"},
    }
    assert effect(experiment) == SUMMARY
    assert limit(experiment) == "50% of connections through toxiproxy/redis"


def test_the_event_is_written_on_the_proxys_service(valid_yaml: str) -> None:
    exp = parse_experiment(_yaml(valid_yaml, FAULTS[0][0]).replace("toxiproxy", "web"))
    api = FakeEventApi()
    events = TargetEvents(api, api, exp, "run1")
    events.phase("steady-state")
    now = datetime.now(timezone.utc)
    events.injected(
        Injection(engine="t", fault_type="tcp-latency", targets=["web/redis"], started_at=now)
    )
    assert events.close(5) is None
    ((_, event),) = api.events
    assert event["involvedObject"] == {
        "apiVersion": "v1",
        "kind": "Service",
        "name": "web",
        "uid": "uid-web",
        "namespace": "tremor-demo",
    }


def test_recover_knows_the_undo_step() -> None:
    assert "clear-toxics" in cli.build_undoers(None)
