"""The request resource, and the watch that stops a run nobody waits for any more."""

from __future__ import annotations

from typing import Any

import pytest

from tremor.crds import run_request_crd
from tremor.resources import ResourceError, RunRequest, run_request_manifest
from tremor.run_request import CHECK_SECONDS, NobodyWaitingError, RequestEnded, RequestWatch
from tremor.runner import RunResult, RunStatus, Verdict, run_experiment
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber


class Requester:
    """A request whose owner beats every ``every`` seconds until ``dies_at``."""

    def __init__(self, clock: FakeClock, *, every: float = 10, dies_at: float = 1e9) -> None:
        self.clock = clock
        self.every = every
        self.dies_at = dies_at
        self.cancel_at = 1e9
        self.delete_at = 1e9
        self.broken_from = 1e9
        self.uid = "uid-1"
        self.reads = 0

    def read(self) -> dict[str, Any] | None:
        self.reads += 1
        now = self.clock.now
        if now >= self.broken_from:
            raise RuntimeError("API server unavailable")
        if now >= self.delete_at:
            return None
        beat = int(min(now, self.dies_at) // self.every)
        return {
            "metadata": {"name": "ask-1", "uid": self.uid},
            "spec": {
                "experiment": "demo",
                "heartbeatAt": f"beat-{beat}",
                "cancel": now >= self.cancel_at,
            },
        }


def _watch(requester: Requester, window: float = 60) -> RequestWatch:
    clock = requester.clock
    return RequestWatch(
        requester.read, uid="uid-1", window_seconds=window, clock=clock, sleep=clock.sleep
    )


@pytest.fixture
def experiment(valid_yaml: str) -> Experiment:
    return parse_experiment(valid_yaml.replace("duration: 30s", "duration: 120s"))


def _run(experiment: Experiment, requester: Requester) -> tuple[RunResult, FakeEngine]:
    engine = FakeEngine()
    watch = _watch(requester)
    watch.await_heartbeat()
    result = run_experiment(
        experiment,
        engine,
        prober=FakeProber(),
        request=watch,
        sleep=requester.clock.sleep,
        clock=requester.clock,
    )
    return result, engine


# --- the resource ---------------------------------------------------------------------------


def test_a_request_names_an_experiment_and_nothing_about_the_fault() -> None:
    (version,) = run_request_crd()["spec"]["versions"]
    spec = version["schema"]["openAPIV3Schema"]["properties"]["spec"]
    assert spec["required"] == ["experiment"]
    assert set(spec["properties"]) == {
        "experiment",
        "requestedBy",
        "heartbeatSeconds",
        "heartbeatAt",
        "cancel",
    }
    assert "x-kubernetes-preserve-unknown-fields" not in spec
    rules = str(spec["x-kubernetes-validations"])
    for fixed in ("experiment", "requestedBy", "heartbeatSeconds"):
        assert f"self.{fixed} == oldSelf.{fixed}" in rules


@pytest.mark.parametrize(
    "extra",
    [
        {"heartbeatSeconds": 5},
        {"heartbeatSeconds": 3600},
        {"requestedBy": "x\n# forged heading"},
        {"approval": "mine"},
        {"experiment": "Not_A_Name"},
    ],
)
def test_requests_that_make_no_sense_are_refused(extra: dict[str, Any]) -> None:
    doc = run_request_manifest("demo", name="ask-1")
    doc["spec"].update(extra)
    with pytest.raises(ResourceError):
        RunRequest.from_resource(doc)


# --- somebody has to be there before the fault ------------------------------------------------


def test_a_run_waits_for_a_heartbeat_before_it_starts() -> None:
    requester = Requester(FakeClock())
    _watch(requester).await_heartbeat()
    assert 10 <= requester.clock.now <= 10 + CHECK_SECONDS


def test_nothing_starts_for_a_requester_that_is_not_there() -> None:
    requester = Requester(FakeClock(), dies_at=0)
    with pytest.raises(NobodyWaitingError, match="heartbeatAt"):
        _watch(requester).await_heartbeat()
    assert requester.clock.now <= 60 + CHECK_SECONDS


def test_a_request_cancelled_meanwhile_does_not_start() -> None:
    requester = Requester(FakeClock(), dies_at=0)
    requester.cancel_at = 3
    with pytest.raises(RequestEnded, match="cancelled"):
        _watch(requester).await_heartbeat()


# --- and all the way through it ------------------------------------------------------------------


def test_a_run_somebody_waits_for_is_left_alone(experiment: Experiment) -> None:
    result, engine = _run(experiment, Requester(FakeClock()))
    assert result.verdict is Verdict.HELD
    assert "halt" not in engine.calls


@pytest.mark.parametrize("how", ["cancel_at", "delete_at"])
def test_cancelling_stops_the_run_and_restores(experiment: Experiment, how: str) -> None:
    requester = Requester(FakeClock())
    setattr(requester, how, 50)
    result, engine = _run(experiment, requester)
    assert result.status is RunStatus.ABORTED
    assert result.verdict is Verdict.INCONCLUSIVE
    assert result.abort_cause == "cancelled"
    assert engine.calls.index("halt") < engine.calls.index("restore")
    assert result.restore is not None
    assert result.restore.ok
    assert requester.clock.now <= 50 + CHECK_SECONDS + 1


def test_a_requester_that_dies_stops_the_run_and_restores(experiment: Experiment) -> None:
    requester = Requester(FakeClock(), dies_at=30)
    result, engine = _run(experiment, requester)
    assert result.abort_cause == "cancelled"
    assert "no heartbeat for 60s" in (result.abort_reason or "")
    assert "restore" in engine.calls
    assert 90 <= requester.clock.now <= 90 + 2 * CHECK_SECONDS


def test_a_request_that_cannot_be_read_counts_as_silence(experiment: Experiment) -> None:
    requester = Requester(FakeClock())
    requester.broken_from = 30
    result, _ = _run(experiment, requester)
    assert result.abort_cause == "cancelled"
    assert requester.clock.now <= 100


def test_a_request_made_again_under_the_same_name_is_not_this_one(experiment: Experiment) -> None:
    requester = Requester(FakeClock())
    watch = _watch(requester)
    watch.await_heartbeat()
    requester.uid = "uid-2"
    with pytest.raises(RequestEnded, match="deleted"):
        watch.check()


def test_a_request_cancelled_during_the_first_checks_injects_nothing(
    experiment: Experiment,
) -> None:
    requester = Requester(FakeClock())
    watch = _watch(requester)
    watch.await_heartbeat()
    requester.cancel_at = requester.clock.now
    engine = FakeEngine()
    result = run_experiment(
        experiment,
        engine,
        prober=FakeProber(),
        request=watch,
        sleep=requester.clock.sleep,
        clock=requester.clock,
    )
    assert result.abort_cause == "cancelled"
    assert not any(c.startswith("inject") for c in engine.calls)


def test_the_api_server_is_not_asked_all_the_time(experiment: Experiment) -> None:
    requester = Requester(FakeClock())
    _run(experiment, requester)
    # Once a second until the first heartbeat, after 10 seconds.
    assert requester.reads <= 10 + requester.clock.now / CHECK_SECONDS
