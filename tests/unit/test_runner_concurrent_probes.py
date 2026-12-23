"""One round's probes run at the same time, and the run never waits on a stuck one to stop."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import pytest
import yaml

from tremor.killswitch import HaltFlag
from tremor.probes import ProbeOutcome
from tremor.runner import (
    CONTROLLER_LAG_SECONDS,
    MAX_CONCURRENT_PROBES,
    ProbeResult,
    RunResult,
    RunStatus,
    Verdict,
    run_experiment,
)
from tremor.schema import Experiment, Probe, parse_experiment
from tremor.symptoms import Symptom

from .fakes import FakeClock, FakeEngine

PASS = ProbeOutcome(ok=True, detail="ok")
FAIL = ProbeOutcome(ok=False, detail="down")


@dataclass
class ScriptedProber:
    """Runs ``during[name]`` while the fault is on, and passes everything before it."""

    engine: FakeEngine
    during: dict[str, Callable[[], ProbeOutcome]] = field(default_factory=dict)

    def evaluate(self, probe: Probe) -> ProbeOutcome:
        injected = any(c.startswith("inject") for c in self.engine.calls)
        restored = "restore" in self.engine.calls
        act = self.during.get(probe.name)
        return act() if act is not None and injected and not restored else PASS


def _experiment(valid_yaml: str, names: list[str], abort_on: str | None = None) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"] = {
        "allowedHosts": ["svc"],
        "intervalSeconds": 5,
        "probes": [{"name": n, "type": "http", "url": "http://svc/"} for n in names],
    }
    data["abortConditions"] = (
        [{"probe": abort_on, "consecutiveFailures": 1}] if abort_on is not None else []
    )
    data["duration"] = "5s"
    return parse_experiment(yaml.safe_dump(data))


@pytest.fixture
def stuck() -> Iterator[Callable[[], ProbeOutcome]]:
    """A probe that answers only when the test is over."""
    release = threading.Event()

    def wait() -> ProbeOutcome:
        release.wait(30)
        return PASS

    yield wait
    release.set()


def _run(
    experiment: Experiment,
    prober: ScriptedProber,
    switch: object = None,
    on_result: Callable[[ProbeResult], None] | None = None,
) -> RunResult:
    clock = FakeClock()
    return run_experiment(
        experiment,
        prober.engine,
        prober=prober,
        kill_switch=switch,  # type: ignore[arg-type]
        on_result=on_result,
        sleep=clock.sleep,
        clock=clock,
    )


def test_the_probes_of_a_round_overlap(valid_yaml: str) -> None:
    together = threading.Barrier(3)

    def meet() -> ProbeOutcome:
        together.wait(5)  # raises unless all three are here at once
        return PASS

    prober = ScriptedProber(FakeEngine(), dict.fromkeys(["a", "b", "c"], meet))
    result = _run(_experiment(valid_yaml, ["a", "b", "c"]), prober)
    assert [r.name for r in result.probe_results if r.phase == "during"] == ["a", "b", "c"]
    assert all(r.ok for r in result.probe_results)


def test_results_are_told_as_they_arrive_and_recorded_in_the_order_of_the_file(
    valid_yaml: str,
) -> None:
    """The verdict endpoint must show a refutation without waiting for a slower probe."""
    told = threading.Event()

    def slow() -> ProbeOutcome:
        assert told.wait(5), "the quick probe's result was held back"
        return PASS

    seen: list[str] = []

    def tell(result: ProbeResult) -> None:
        if result.phase == "during":
            seen.append(result.name)
            if result.name == "quick":
                told.set()

    prober = ScriptedProber(FakeEngine(), {"slow": slow, "quick": lambda: FAIL})
    result = _run(_experiment(valid_yaml, ["slow", "quick"]), prober, on_result=tell)
    assert seen == ["quick", "slow"]
    assert [r.name for r in result.probe_results] == ["slow", "quick"] * 3
    assert all(r.ok for r in result.probe_results if r.name == "slow")


def test_a_tripped_abort_does_not_wait_for_a_stuck_probe(
    valid_yaml: str, stuck: Callable[[], ProbeOutcome]
) -> None:
    prober = ScriptedProber(FakeEngine(), {"stuck": stuck, "down": lambda: FAIL})
    started = time.monotonic()
    result = _run(_experiment(valid_yaml, ["stuck", "down"], abort_on="down"), prober)
    assert time.monotonic() - started < 5
    assert result.status is RunStatus.ABORTED
    assert "down" in (result.abort_reason or "")
    assert [r.name for r in result.probe_results if r.phase == "during"] == ["down"]
    assert "restore" in prober.engine.calls


def test_the_kill_switch_does_not_wait_for_a_stuck_probe(
    valid_yaml: str, stuck: Callable[[], ProbeOutcome]
) -> None:
    prober = ScriptedProber(FakeEngine())
    probing = threading.Event()

    def note_and_wait() -> ProbeOutcome:
        probing.set()
        return stuck()

    prober.during["stuck"] = note_and_wait

    @dataclass
    class Switch:
        location: str = "ConfigMap test/tremor-halt"

        def read(self) -> HaltFlag | None:
            return HaltFlag(reason="incident") if probing.is_set() else None

    # The switch is read on real time here, because the wait for a probe is real too.
    started = time.monotonic()
    result = run_experiment(
        _experiment(valid_yaml, ["stuck", "quick"]).model_copy(
            update={
                "steady_state": _experiment(valid_yaml, ["stuck", "quick"]).steady_state.model_copy(
                    update={"interval_seconds": 1}
                )
            }
        ),
        prober.engine,
        prober=prober,
        kill_switch=Switch(),
    )
    assert time.monotonic() - started < 10
    assert result.abort_cause == "kill-switch"
    # What had answered by then is still evidence.
    assert [r.name for r in result.probe_results if r.phase == "during"] == ["quick"]
    assert "restore" in prober.engine.calls


def test_a_long_list_of_probes_runs_a_few_at_a_time(valid_yaml: str) -> None:
    lock = threading.Lock()
    running, most = 0, 0

    def count() -> ProbeOutcome:
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.02)
        with lock:
            running -= 1
        return PASS

    names = [f"p{n}" for n in range(MAX_CONCURRENT_PROBES + 5)]
    prober = ScriptedProber(FakeEngine(), dict.fromkeys(names, count))
    result = _run(_experiment(valid_yaml, names), prober)
    assert 1 < most <= MAX_CONCURRENT_PROBES
    assert [r.name for r in result.probe_results if r.phase == "during"] == names


def test_a_process_out_of_threads_still_probes(
    valid_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pod can be at its process limit. The run must go on to restore, not crash."""

    class NoThreads(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr("tremor.runner.threading.Thread", NoThreads)
    result = _run(_experiment(valid_yaml, ["a", "b"]), ScriptedProber(FakeEngine()))
    assert result.status is RunStatus.COMPLETED
    assert [r.name for r in result.probe_results] == ["a", "b"] * 3


def _replica_probe(valid_yaml: str, check: str = "available-replicas") -> Experiment:
    data = yaml.safe_load(valid_yaml)
    what = (
        {"workload": {"kind": "Deployment", "name": "demo"}, "comparator": ">=", "threshold": 3}
        if check == "available-replicas"
        else {"comparator": "<=", "threshold": 0}
    )
    data["steadyState"] = {
        "probes": [{"name": "k", "type": "kubernetes", "check": check, **what}],
    }
    data["abortConditions"] = []
    return parse_experiment(yaml.safe_dump(data))


@dataclass
class LateController:
    """Fails with a threshold breach for the first ``late`` checks after the restore."""

    engine: FakeEngine
    late: int
    checks: int = 0

    def evaluate(self, probe: Probe) -> ProbeOutcome:
        if "restore" not in self.engine.calls:
            return PASS
        self.checks += 1
        if self.checks > self.late:
            return PASS
        return ProbeOutcome(ok=False, detail="late", symptom=Symptom.KUBERNETES_THRESHOLD)


@pytest.mark.parametrize(("late", "held"), [(3, True), (10_000, False)])
def test_the_final_check_gives_controllers_a_moment(valid_yaml: str, late: int, held: bool) -> None:
    """The pods are ready before the Deployment's status says so."""
    prober = LateController(FakeEngine(), late)
    clock = FakeClock()
    result = run_experiment(
        _replica_probe(valid_yaml), prober.engine, prober=prober, sleep=clock.sleep, clock=clock
    )
    assert (result.verdict is Verdict.HELD) is held
    assert [r.phase for r in result.probe_results].count("after") == 1
    assert clock.now <= 30 + CONTROLLER_LAG_SECONDS + 1


def test_a_restart_count_cannot_recover_so_it_is_not_checked_again(valid_yaml: str) -> None:
    prober = LateController(FakeEngine(), late=1)
    clock = FakeClock()
    result = run_experiment(
        _replica_probe(valid_yaml, "restart-count"),
        prober.engine,
        prober=prober,
        sleep=clock.sleep,
        clock=clock,
    )
    assert result.verdict is Verdict.REFUTED
    assert prober.checks == 1
