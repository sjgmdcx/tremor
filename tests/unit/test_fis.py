from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from tremor.fis import (
    FisError,
    handle_state_change,
    parse_state_change,
    stop_experiment,
)
from tremor.runner import Verdict
from tremor.schema import parse_experiment

from .fakes import FakeClock, FakeProber

FIS_ID = "EXP0123456789abcdef"


# The shape AWS documents: the state is under "new-state", not "state".
# https://docs.aws.amazon.com/fis/latest/userguide/monitoring-eventbridge.html
def _event(status: str = "running", experiment_id: str = FIS_ID) -> dict[str, Any]:
    return {
        "version": "0",
        "source": "aws.fis",
        "detail-type": "FIS Experiment State Change",
        "detail": {
            "experiment-id": experiment_id,
            "experiment-template-id": "EXTabc123",
            "new-state": {"status": status, "reason": "test"},
            "old-state": {"status": "initiating", "reason": "test"},
        },
    }


@dataclass
class FakeFisClient:
    status: str = "stopping"
    calls: list[str] = field(default_factory=list)

    def stop_experiment(self, id: str) -> dict[str, Any]:
        self.calls.append(id)
        return {"experiment": {"id": id, "state": {"status": self.status}}}


def test_parses_a_running_state_change() -> None:
    change = parse_state_change(_event("running"))

    assert change is not None
    assert change.experiment_id == FIS_ID
    assert change.status == "running"


@pytest.mark.parametrize(
    "event",
    [
        {**_event(), "source": "aws.ec2"},
        {**_event(), "detail-type": "EC2 Instance State-change Notification"},
        {"source": "aws.fis", "detail-type": "FIS Experiment State Change"},
        {**_event(), "detail": "not an object"},
    ],
)
def test_ignores_events_that_are_not_fis_state_changes(event: dict[str, Any]) -> None:
    assert parse_state_change(event) is None


def test_stop_experiment_calls_the_fis_api_and_returns_the_status() -> None:
    client = FakeFisClient(status="stopping")

    assert stop_experiment(client, FIS_ID) == "stopping"
    assert client.calls == [FIS_ID]


def test_stop_experiment_rejects_an_unexpected_response() -> None:
    class Odd:
        def stop_experiment(self, id: str) -> dict[str, Any]:
            return {"unexpected": True}

    with pytest.raises(FisError):
        stop_experiment(Odd(), FIS_ID)


def _handle(
    valid_yaml: str,
    event: dict[str, Any],
    client: FakeFisClient,
    *,
    prober: FakeProber,
    stop_on_refute: bool,
    expected_id: str = FIS_ID,
) -> Any:
    clock = FakeClock()
    return handle_state_change(
        parse_experiment(valid_yaml),
        event,
        fis_experiment_id=expected_id,
        client=client,
        stop_on_refute=stop_on_refute,
        prober=prober,
        sleep=clock.sleep,
        clock=clock,
    )


def test_running_event_starts_an_observe_run_and_held_does_not_stop(valid_yaml: str) -> None:
    client = FakeFisClient()

    outcome = _handle(valid_yaml, _event(), client, prober=FakeProber(), stop_on_refute=True)

    assert outcome.result is not None
    assert outcome.result.verdict is Verdict.HELD
    assert outcome.result.started_by == f"aws-fis:{FIS_ID}"
    assert client.calls == []


def test_refuted_run_stops_the_fis_experiment_when_enabled(valid_yaml: str) -> None:
    client = FakeFisClient()
    prober = FakeProber(script={"demo-responds": [True, False, False, False, False, False]})

    outcome = _handle(valid_yaml, _event(), client, prober=prober, stop_on_refute=True)

    assert outcome.result is not None
    assert outcome.result.verdict is Verdict.REFUTED
    assert client.calls == [FIS_ID]
    assert outcome.stopped_status == "stopping"


def test_refuted_run_does_not_stop_without_the_flag(valid_yaml: str) -> None:
    client = FakeFisClient()
    prober = FakeProber(script={"demo-responds": [True, False, False, False, False, False]})

    outcome = _handle(valid_yaml, _event(), client, prober=prober, stop_on_refute=False)

    assert outcome.result is not None
    assert outcome.result.verdict is Verdict.REFUTED
    assert client.calls == []


def test_event_for_another_experiment_is_ignored(valid_yaml: str) -> None:
    client = FakeFisClient()

    outcome = _handle(
        valid_yaml,
        _event(experiment_id="EXPother"),
        client,
        prober=FakeProber(),
        stop_on_refute=True,
    )

    assert outcome.result is None
    assert outcome.action == "ignored"
    assert client.calls == []


def test_non_running_state_is_ignored(valid_yaml: str) -> None:
    client = FakeFisClient()

    outcome = _handle(
        valid_yaml, _event(status="completed"), client, prober=FakeProber(), stop_on_refute=True
    )

    assert outcome.action == "ignored"
    assert outcome.result is None


def test_cli_fis_ignores_an_event_for_another_experiment(
    tmp_path: Any, experiment_file: Any
) -> None:
    from tremor import cli

    event_file = tmp_path / "event.json"
    event_file.write_text(
        '{"source": "aws.fis", "detail-type": "FIS Experiment State Change",'
        ' "detail": {"experiment-id": "EXPother", "new-state": {"status": "running"}}}',
        encoding="utf-8",
    )

    code = cli.main(
        [
            "fis",
            str(experiment_file),
            "--event",
            str(event_file),
            "--fis-experiment-id",
            FIS_ID,
            "--report-dir",
            str(tmp_path / "reports"),
        ]
    )

    assert code == 0
    assert not (tmp_path / "reports").exists()
