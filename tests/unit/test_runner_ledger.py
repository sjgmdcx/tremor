"""The runner writes a ledger entry before injecting and closes it after restore."""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from tremor.engines.base import (
    EngineError,
    Injection,
    UndoAction,
    UndoRecorder,
)
from tremor.ledger import EntryState, Ledger
from tremor.runner import LedgerNote, RunResult, RunStatus, Verdict, run_experiment
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock, FakeEngine, FakeProber
from .ledger_fakes import MemoryStore


@pytest.fixture
def experiment(valid_yaml: str) -> Experiment:
    return parse_experiment(valid_yaml)


@dataclass
class RecordingEngine(FakeEngine):
    """Records one undo step before its pretend change, like the real engines."""

    store: MemoryStore | None = None
    recorder: UndoRecorder | None = None
    run_id: str | None = None
    bindings: list[str | None] = field(default_factory=list)
    entry_seen_at_inject: bool = False

    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        self.recorder = recorder
        self.run_id = run_id
        self.bindings.append(None if recorder is None else run_id)

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        if self.store is not None:
            self.entry_seen_at_inject = bool(self.store.list())
        if not dry_run and self.recorder is not None:
            try:
                self.recorder(
                    UndoAction(
                        kind="uncordon",
                        label="uncordon worker-1",
                        manual="kubectl uncordon worker-1",
                        params={"node": "worker-1", "runId": self.run_id or ""},
                    )
                )
            except Exception as exc:
                raise EngineError(f"could not record the undo step: {exc}") from exc
        return super().inject(experiment, dry_run=dry_run)


def _note(result: RunResult) -> LedgerNote:
    assert result.ledger is not None
    return result.ledger


def _run(
    experiment: Experiment,
    store: MemoryStore,
    engine: FakeEngine | None = None,
    prober: FakeProber | None = None,
    dry_run: bool = False,
) -> tuple[RunResult, FakeEngine]:
    clock = FakeClock()
    engine = engine or RecordingEngine(store=store)
    result = run_experiment(
        experiment,
        engine,
        prober=prober or FakeProber(),
        ledger=Ledger(store, holder="test/1", heartbeat_seconds=0),
        run_id="run0001",
        sleep=clock.sleep,
        clock=clock,
        dry_run=dry_run,
    )
    return result, engine


def test_entry_written_before_inject_and_deleted_after_restore(experiment: Experiment) -> None:
    store = MemoryStore()
    result, engine = _run(experiment, store)
    assert isinstance(engine, RecordingEngine)
    assert engine.entry_seen_at_inject
    assert store.writes[0] == "create run0001"
    assert "replace run0001 open" in store.writes  # the undo step
    assert store.writes[-1] == "delete run0001"
    assert store.list() == []
    assert result.run_id == "run0001"
    assert result.ledger is not None
    assert _note(result).state == "closed"
    assert _note(result).entry == "tremor-fault-run0001"
    assert result.verdict is Verdict.HELD


def test_engine_bound_to_run_id_and_unbound_after(experiment: Experiment) -> None:
    store = MemoryStore()
    _, engine = _run(experiment, store)
    assert isinstance(engine, RecordingEngine)
    assert engine.bindings == ["run0001", None]


def test_open_failure_injects_nothing(experiment: Experiment) -> None:
    store = MemoryStore(fail_create=True)
    result, engine = _run(experiment, store)
    assert not any(c.startswith("inject") for c in engine.calls)
    assert "restore" not in engine.calls
    assert result.status is RunStatus.FAILED
    assert "ledger" in (result.error or "")
    assert _note(result).state == "not-written"


def test_record_failure_stops_the_change_and_restores(experiment: Experiment) -> None:
    class FailAfterCreate(MemoryStore):
        def replace(self, entry, version, heartbeat_at):  # type: ignore[no-untyped-def]
            if entry.actions and entry.restore_detail is None:
                raise RuntimeError("apiserver busy")
            super().replace(entry, version, heartbeat_at)

    store = FailAfterCreate()
    result, engine = _run(experiment, store)
    assert result.status is RunStatus.FAILED
    assert "restore" in engine.calls
    assert "could not record" in (result.error or "")


def test_failed_restore_leaves_entry_open(experiment: Experiment) -> None:
    store = MemoryStore()
    engine = RecordingEngine(store=store, restore_ok=False)
    result, _ = _run(experiment, store, engine=engine)
    (stored,) = store.list()
    assert stored.entry.state is EntryState.OPEN
    assert stored.entry.restore_detail == "1/2 ready after 120s"
    assert [a.label for a in stored.entry.actions] == ["uncordon worker-1"]
    assert _note(result).state == "open"


def test_abort_still_closes_after_restore(experiment: Experiment) -> None:
    store = MemoryStore()
    prober = FakeProber(script={"demo-responds": [True, False]})
    result, engine = _run(experiment, store, prober=prober)
    assert result.status is RunStatus.ABORTED
    assert engine.calls.index("halt") < engine.calls.index("restore")
    assert store.list() == []


def test_close_failure_is_reported_not_fatal(experiment: Experiment) -> None:
    store = MemoryStore(fail_delete=True)
    result, _ = _run(experiment, store)
    assert result.verdict is Verdict.HELD
    assert _note(result).state == "open"
    assert "delete refused" in (_note(result).detail or "")


def test_dry_run_writes_nothing(experiment: Experiment) -> None:
    store = MemoryStore()
    result, _ = _run(experiment, store, dry_run=True)
    assert store.writes == []
    assert result.ledger is None


def test_not_steady_writes_nothing(experiment: Experiment) -> None:
    store = MemoryStore()
    prober = FakeProber(script={"demo-responds": [False]})
    result, _ = _run(experiment, store, prober=prober)
    assert result.status is RunStatus.NOT_STEADY
    assert store.writes == []


def test_engine_without_recorder_still_gets_an_entry(experiment: Experiment) -> None:
    store = MemoryStore()
    result, _ = _run(experiment, store, engine=FakeEngine())
    assert store.writes == ["create run0001", "delete run0001"]
    assert _note(result).state == "closed"


def test_inject_error_after_open_restores_and_closes(experiment: Experiment) -> None:
    store = MemoryStore()
    engine = RecordingEngine(store=store, fail_inject=True)
    result, _ = _run(experiment, store, engine=engine)
    assert result.status is RunStatus.FAILED
    assert "restore" in engine.calls
    assert store.list() == []


def test_run_id_generated_when_not_given(experiment: Experiment) -> None:
    clock = FakeClock()
    result = run_experiment(
        experiment, FakeEngine(), prober=FakeProber(), sleep=clock.sleep, clock=clock
    )
    assert len(result.run_id or "") == 12
    assert result.ledger is None


def test_checkpoint_failure_after_open_closes_the_entry(experiment: Experiment) -> None:
    store = MemoryStore()
    engine = RecordingEngine(store=store)
    clock = FakeClock()

    def checkpoint(_: RunResult) -> None:
        assert store.list(), "the ledger entry is written before the pre-injection report"
        raise OSError("disk full")

    result = run_experiment(
        experiment,
        engine,
        prober=FakeProber(),
        ledger=Ledger(store, holder="t", heartbeat_seconds=0),
        run_id="run0001",
        checkpoint=checkpoint,
        sleep=clock.sleep,
        clock=clock,
    )
    assert result.status is RunStatus.FAILED
    assert not any(c.startswith("inject") for c in engine.calls)
    assert store.list() == []
    assert _note(result).state == "closed"
