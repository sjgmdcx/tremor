"""Every run stops within one probe interval of the kill switch going on."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import pytest

from tremor.engines.base import Injection
from tremor.killswitch import HaltFlag, KillSwitchError
from tremor.ledger import Ledger
from tremor.runner import RunResult, RunStatus, Verdict, run_experiment
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber
from .ledger_fakes import MemoryStore


@dataclass
class TimedSwitch:
    """Goes on, or stops answering, at a given time on the fake clock."""

    clock: FakeClock
    on_at: float = float("inf")
    broken_at: float = float("inf")
    location: str = "ConfigMap test/tremor-halt"
    reads: int = 0

    def read(self) -> HaltFlag | None:
        self.reads += 1
        if self.clock() >= self.broken_at:
            raise KillSwitchError("API server unavailable")
        return HaltFlag(reason="incident", by="alice") if self.clock() >= self.on_at else None


@pytest.fixture
def experiment(valid_yaml: str) -> Experiment:
    # 30s duration, 5s interval.
    return parse_experiment(valid_yaml)


def _run(
    experiment: Experiment,
    switch: TimedSwitch,
    engine: FakeEngine | None = None,
    prober: FakeProber | None = None,
    store: MemoryStore | None = None,
    dry_run: bool = False,
) -> tuple[RunResult, FakeEngine]:
    engine = engine or FakeEngine()
    clock = switch.clock
    result = run_experiment(
        experiment,
        engine,
        prober=prober or FakeProber(),
        kill_switch=switch,
        ledger=Ledger(store, holder="t", heartbeat_seconds=0) if store is not None else None,
        dry_run=dry_run,
        sleep=clock.sleep,
        clock=clock,
    )
    return result, engine


@pytest.mark.parametrize("on_at", [0.5, 5, 7, 14.9, 24])
def test_a_run_aborts_within_one_interval_and_restores(
    experiment: Experiment, on_at: float
) -> None:
    clock = FakeClock()
    result, engine = _run(experiment, TimedSwitch(clock, on_at=on_at))

    assert result.status is RunStatus.ABORTED
    assert clock.now - on_at <= experiment.steady_state.interval_seconds
    assert "kill switch" in (result.abort_reason or "")
    assert "incident" in (result.abort_reason or "")
    assert engine.calls.index("halt") < engine.calls.index("restore")
    assert result.restore is not None
    assert result.restore.ok


def test_a_stopped_run_proves_nothing(experiment: Experiment) -> None:
    result, _ = _run(experiment, TimedSwitch(FakeClock(), on_at=7))
    assert result.verdict is Verdict.INCONCLUSIVE
    assert result.abort_cause == "kill-switch"
    assert not any(r.phase == "after" for r in result.probe_results)


def test_the_ledger_entry_closes_after_the_restore(experiment: Experiment) -> None:
    store = MemoryStore()
    result, _ = _run(experiment, TimedSwitch(FakeClock(), on_at=7), store=store)
    assert result.ledger is not None
    assert result.ledger.state == "closed"
    assert store.list() == []


def test_nothing_is_injected_while_the_switch_is_on(experiment: Experiment) -> None:
    store = MemoryStore()
    result, engine = _run(experiment, TimedSwitch(FakeClock(), on_at=0), store=store)
    assert result.status is RunStatus.ABORTED
    assert result.verdict is Verdict.INCONCLUSIVE
    assert not any(c.startswith("inject") for c in engine.calls)
    assert "restore" not in engine.calls
    assert store.writes == []


def test_an_unreadable_switch_stops_the_run(experiment: Experiment) -> None:
    result, engine = _run(experiment, TimedSwitch(FakeClock(), broken_at=7))
    assert result.status is RunStatus.ABORTED
    assert "cannot be read" in (result.abort_reason or "")
    assert "restore" in engine.calls


def test_slow_probes_do_not_hide_the_switch(experiment: Experiment) -> None:
    """Checked between probes too: the wait is one probe, not a whole slow round."""
    clock = FakeClock()

    @dataclass
    class SlowProber(FakeProber):
        def evaluate(self, probe):  # type: ignore[no-untyped-def]
            clock.sleep(20)
            return super().evaluate(probe)

    # Two probes before injection take 40s, so the first check during is at 40s.
    result, _ = _run(experiment, TimedSwitch(clock, on_at=41), prober=SlowProber())
    assert result.status is RunStatus.ABORTED
    assert [r.phase for r in result.probe_results].count("during") == 1


def test_a_long_injection_can_be_stopped(experiment: Experiment) -> None:
    """An engine that waits while injecting, such as a drain, asks the runner as it goes."""

    @dataclass
    class SlowEngine(FakeEngine):
        check: Callable[[], None] | None = None

        def set_stop_check(self, check: Callable[[], None] | None) -> None:
            self.check = check

        def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
            self.calls.append("inject")
            for _ in range(100):
                assert self.check is not None
                self.check()
                clock.sleep(1)
            raise AssertionError("never stopped")

    clock = FakeClock()
    engine = SlowEngine()
    result, _ = _run(experiment, TimedSwitch(clock, on_at=12), engine=engine)
    assert result.status is RunStatus.ABORTED
    assert clock.now <= 17
    assert "restore" in engine.calls
    assert engine.check is None  # unbound afterwards


def test_a_dry_run_ignores_the_switch(experiment: Experiment) -> None:
    switch = TimedSwitch(FakeClock(), on_at=0)
    result, _ = _run(experiment, switch, dry_run=True)
    assert result.status is RunStatus.COMPLETED
    assert switch.reads == 0
