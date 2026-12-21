"""The fault ledger: durable entries before injection, and recovery of orphaned faults."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import pytest

from tremor.engines.base import UndoAction
from tremor.ledger import (
    DATA_KEY,
    HEARTBEAT_ANNOTATION,
    ConfigMapStore,
    EntryState,
    Ledger,
    LedgerConflictError,
    LedgerEntry,
    LedgerError,
    is_orphaned,
    ledger_deadline_seconds,
    recover,
)
from tremor.schema import Experiment, parse_experiment

from .ledger_fakes import FakeConfigMapApi, MemoryStore

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def _uncordon(node: str = "worker-1") -> UndoAction:
    return UndoAction(
        kind="uncordon",
        label=f"uncordon {node}",
        manual=f"kubectl uncordon {node}",
        params={"node": node, "runId": "abc123"},
    )


def _entry(run_id: str = "abc123", **kw: object) -> LedgerEntry:
    base: dict[str, object] = {
        "run_id": run_id,
        "experiment": "demo",
        "engine": "kubernetes",
        "fault_type": "node-cordon",
        "context": "kind-tremor",
        "holder": "host/1",
        "opened_at": T0,
        "expires_at": T0 + timedelta(minutes=10),
    }
    base.update(kw)
    return LedgerEntry.model_validate(base)


@pytest.fixture
def experiment(valid_yaml: str) -> Experiment:
    return parse_experiment(valid_yaml)


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


# --- runner side -------------------------------------------------------------------


def test_open_writes_entry_before_anything_else(experiment: Experiment) -> None:
    store = MemoryStore()
    ledger = Ledger(store, holder="host/1", clock=Clock(), heartbeat_seconds=0)
    fault = ledger.open(
        run_id="abc123", experiment=experiment, engine="kubernetes", context="kind-tremor"
    )
    (stored,) = store.list()
    assert stored.entry.state is EntryState.OPEN
    assert stored.entry.experiment == experiment.metadata.name
    assert stored.entry.fault_type == "pod-delete"
    assert stored.entry.expires_at == T0 + timedelta(seconds=ledger_deadline_seconds(experiment))
    assert stored.entry.actions == []
    assert fault.entry_name == "tremor-fault-abc123"


def test_record_appends_action_durably(experiment: Experiment) -> None:
    store = MemoryStore()
    fault = Ledger(store, holder="h", clock=Clock(), heartbeat_seconds=0).open(
        run_id="abc123", experiment=experiment, engine="kubernetes", context=None
    )
    fault.record(_uncordon("a"))
    fault.record(_uncordon("b"))
    (stored,) = store.list()
    assert [a.params["node"] for a in stored.entry.actions] == ["a", "b"]


def test_record_failure_raises_so_the_change_is_not_made(experiment: Experiment) -> None:
    store = MemoryStore()
    fault = Ledger(store, holder="h", clock=Clock(), heartbeat_seconds=0).open(
        run_id="abc123", experiment=experiment, engine="kubernetes", context=None
    )
    store.fail_replace = True
    with pytest.raises(LedgerError):
        fault.record(_uncordon())


def test_open_failure_raises(experiment: Experiment) -> None:
    store = MemoryStore(fail_create=True)
    with pytest.raises(LedgerError):
        Ledger(store, holder="h", clock=Clock(), heartbeat_seconds=0).open(
            run_id="x", experiment=experiment, engine="kubernetes", context=None
        )


def test_close_deletes_entry(experiment: Experiment) -> None:
    store = MemoryStore()
    fault = Ledger(store, holder="h", clock=Clock(), heartbeat_seconds=0).open(
        run_id="abc123", experiment=experiment, engine="kubernetes", context=None
    )
    fault.close()
    assert store.list() == []


def test_leave_open_keeps_entry_with_restore_detail(experiment: Experiment) -> None:
    store = MemoryStore()
    fault = Ledger(store, holder="h", clock=Clock(), heartbeat_seconds=0).open(
        run_id="abc123", experiment=experiment, engine="kubernetes", context=None
    )
    fault.leave_open("could not uncordon worker-1")
    (stored,) = store.list()
    assert stored.entry.state is EntryState.OPEN
    assert stored.entry.restore_detail == "could not uncordon worker-1"


def test_beat_updates_heartbeat(experiment: Experiment) -> None:
    store = MemoryStore()
    clock = Clock()
    fault = Ledger(store, holder="h", clock=clock, heartbeat_seconds=0).open(
        run_id="abc123", experiment=experiment, engine="kubernetes", context=None
    )
    clock.now = T0 + timedelta(seconds=30)
    fault.beat()
    (stored,) = store.list()
    assert stored.heartbeat_at == T0 + timedelta(seconds=30)


def test_beat_failure_is_counted_not_raised(experiment: Experiment) -> None:
    store = MemoryStore()
    fault = Ledger(store, holder="h", clock=Clock(), heartbeat_seconds=0).open(
        run_id="abc123", experiment=experiment, engine="kubernetes", context=None
    )
    store.fail_heartbeat = True
    fault.beat()
    assert fault.heartbeat_failures == 1


def test_heartbeat_thread_beats_and_stops(experiment: Experiment) -> None:
    store = MemoryStore()
    fault = Ledger(store, holder="h", heartbeat_seconds=0.01).open(
        run_id="abc123", experiment=experiment, engine="kubernetes", context=None
    )
    fault.start_heartbeat()
    import time

    deadline = time.monotonic() + 2
    while not store.heartbeats and time.monotonic() < deadline:
        time.sleep(0.01)
    fault.stop_heartbeat()
    assert store.heartbeats
    count = len(store.heartbeats)
    time.sleep(0.05)
    assert len(store.heartbeats) == count


def test_deadline_covers_duration_restore_and_margin(experiment: Experiment) -> None:
    seconds = ledger_deadline_seconds(experiment)
    assert seconds >= experiment.duration_seconds + experiment.restore.timeout_seconds + 60


# --- orphan detection ----------------------------------------------------------------


def test_live_entry_is_not_orphaned() -> None:
    store = MemoryStore()
    store.create(_entry())
    (stored,) = store.list()
    assert not is_orphaned(stored, now=T0 + timedelta(seconds=30), stale_seconds=90)


def test_stale_heartbeat_is_orphaned() -> None:
    store = MemoryStore()
    store.create(_entry())
    (stored,) = store.list()
    assert is_orphaned(stored, now=T0 + timedelta(seconds=91), stale_seconds=90)


def test_past_expiry_is_orphaned_even_with_fresh_heartbeat() -> None:
    store = MemoryStore()
    store.create(_entry(expires_at=T0 + timedelta(seconds=60)))
    store.heartbeat("abc123", T0 + timedelta(seconds=100))
    (stored,) = store.list()
    assert is_orphaned(stored, now=T0 + timedelta(seconds=101), stale_seconds=90)


def test_recovered_entry_is_never_orphaned() -> None:
    store = MemoryStore()
    store.create(_entry(state=EntryState.RECOVERED))
    (stored,) = store.list()
    assert not is_orphaned(stored, now=T0 + timedelta(days=1), stale_seconds=90)


def _recording(calls: list[str]) -> Callable[[UndoAction], tuple[str, str]]:
    def undo(action: UndoAction) -> tuple[str, str]:
        calls.append(action.label)
        return "undone", ""

    return undo


# --- recover -----------------------------------------------------------------------


def _store_with(*actions: UndoAction, run_id: str = "abc123") -> MemoryStore:
    store = MemoryStore()
    store.create(_entry(run_id=run_id, actions=list(actions)))
    return store


LATER = T0 + timedelta(minutes=5)


def test_recover_undoes_actions_in_reverse_and_marks_recovered() -> None:
    store = _store_with(_uncordon("a"), _uncordon("b"))
    seen: list[str] = []

    def undo(action: UndoAction) -> tuple[str, str]:
        seen.append(action.params["node"])
        return "undone", f"uncordoned {action.params['node']}"

    (report,) = recover(store, {"uncordon": undo}, by="tester", now=LATER)
    assert seen == ["b", "a"]
    assert report.decision == "recovered"
    assert [o.result for o in report.outcomes] == ["undone", "undone"]
    (stored,) = store.list()
    assert stored.entry.state is EntryState.RECOVERED
    assert stored.entry.recovered_by == "tester"
    assert stored.entry.recovered_at == LATER


def test_recover_is_idempotent() -> None:
    store = _store_with(_uncordon())
    calls: list[str] = []

    def undo(action: UndoAction) -> tuple[str, str]:
        calls.append("x")
        return "undone", "ok"

    recover(store, {"uncordon": undo}, by="t", now=LATER)
    again = recover(store, {"uncordon": undo}, by="t", now=LATER + timedelta(minutes=1))
    assert again == []
    assert calls == ["x"]


def test_recover_leaves_live_runs_alone() -> None:
    store = _store_with(_uncordon())
    (report,) = recover(
        store, {"uncordon": lambda a: ("undone", "")}, by="t", now=T0 + timedelta(seconds=10)
    )
    assert report.decision == "skipped-live"
    assert store.list()[0].entry.state is EntryState.OPEN


def test_force_recovers_a_live_run_only_when_named() -> None:
    store = _store_with(_uncordon())
    with pytest.raises(ValueError, match="run id"):
        recover(store, {}, by="t", now=T0, force=True)
    (report,) = recover(
        store,
        {"uncordon": lambda a: ("undone", "")},
        by="t",
        now=T0 + timedelta(seconds=10),
        force=True,
        run_id="abc123",
    )
    assert report.decision == "recovered"


def test_recover_only_named_run() -> None:
    store = _store_with(_uncordon(), run_id="one")
    store.create(_entry(run_id="two", actions=[_uncordon()]))
    reports = recover(
        store, {"uncordon": lambda a: ("undone", "")}, by="t", now=LATER, run_id="two"
    )
    assert [r.run_id for r in reports] == ["two"]
    states = {s.entry.run_id: s.entry.state for s in store.list()}
    assert states == {"one": EntryState.OPEN, "two": EntryState.RECOVERED}


def test_failed_action_keeps_entry_open_with_manual_step() -> None:
    store = _store_with(_uncordon("a"), _uncordon("b"))

    def undo(action: UndoAction) -> tuple[str, str]:
        if action.params["node"] == "b":
            raise RuntimeError("apiserver said no")
        return "already-undone", "not cordoned"

    (report,) = recover(store, {"uncordon": undo}, by="t", now=LATER)
    assert report.decision == "incomplete"
    failed = [o for o in report.outcomes if o.result == "failed"]
    assert len(failed) == 1
    assert "apiserver said no" in failed[0].detail
    assert failed[0].manual == "kubectl uncordon b"
    (stored,) = store.list()
    assert stored.entry.state is EntryState.OPEN
    assert stored.entry.outcomes == report.outcomes


def test_missing_undoer_is_a_failure_not_a_crash() -> None:
    store = _store_with(_uncordon())
    (report,) = recover(store, {}, by="t", now=LATER)
    assert report.decision == "incomplete"
    assert "no way to undo" in report.outcomes[0].detail


def test_entry_with_no_actions_is_recovered_with_nothing_to_undo() -> None:
    store = _store_with()
    (report,) = recover(store, {}, by="t", now=LATER)
    assert report.decision == "recovered"
    assert report.outcomes == []


def test_dry_run_changes_nothing() -> None:
    store = _store_with(_uncordon())
    called: list[str] = []
    (report,) = recover(
        store,
        {"uncordon": _recording(called)},
        by="t",
        now=LATER,
        dry_run=True,
    )
    assert report.decision == "would-recover"
    assert called == []
    assert store.list()[0].entry.state is EntryState.OPEN


def test_claim_conflict_skips_entry() -> None:
    class Racing(MemoryStore):
        def replace(self, entry: LedgerEntry, version: str | None, heartbeat_at: datetime) -> None:
            if version is not None:
                raise LedgerConflictError("someone else got there")
            super().replace(entry, version, heartbeat_at)

    store = Racing()
    store.create(_entry(actions=[_uncordon()]))
    called: list[str] = []
    (report,) = recover(store, {"uncordon": _recording(called)}, by="t", now=LATER)
    assert report.decision == "skipped-conflict"
    assert called == []


def test_stale_recovering_entry_is_retried() -> None:
    store = _store_with(_uncordon())
    entry = store.list()[0].entry.model_copy(update={"state": EntryState.RECOVERING})
    store.replace(entry, None, T0)
    (report,) = recover(store, {"uncordon": lambda a: ("undone", "")}, by="t", now=LATER)
    assert report.decision == "recovered"


def test_prune_removes_only_recovered() -> None:
    from tremor.ledger import prune

    store = _store_with(_uncordon(), run_id="open1")
    store.create(_entry(run_id="done1", state=EntryState.RECOVERED))
    assert prune(store) == ["done1"]
    assert [s.entry.run_id for s in store.list()] == ["open1"]


# --- ConfigMap store ----------------------------------------------------------------


def test_configmap_store_round_trip() -> None:
    api = FakeConfigMapApi()
    store = ConfigMapStore(api, "tremor-system")
    store.create(_entry(actions=[_uncordon()]))
    obj = api.objects[("tremor-system", "tremor-fault-abc123")]
    labels = obj["metadata"]["labels"]
    assert labels["app.kubernetes.io/managed-by"] == "tremor"
    assert labels["tremor.dev/ledger"] == "fault"
    assert labels["tremor.dev/state"] == "open"
    assert json.loads(obj["data"][DATA_KEY])["runId"] == "abc123"
    assert obj["metadata"]["annotations"][HEARTBEAT_ANNOTATION] == T0.isoformat()
    (stored,) = store.list()
    assert stored.entry.actions[0].params["node"] == "worker-1"
    assert stored.heartbeat_at == T0
    assert store.location == "ConfigMaps in namespace tremor-system"


def test_configmap_store_replace_honours_version() -> None:
    api = FakeConfigMapApi()
    store = ConfigMapStore(api, "ns")
    store.create(_entry())
    (stored,) = store.list()
    store.heartbeat("abc123", T0 + timedelta(seconds=10))
    changed = stored.entry.model_copy(update={"state": EntryState.RECOVERING})
    with pytest.raises(LedgerConflictError):
        store.replace(changed, stored.version, T0)
    (fresh,) = store.list()
    store.replace(changed, fresh.version, T0 + timedelta(seconds=20))
    (after,) = store.list()
    assert after.entry.state is EntryState.RECOVERING
    labels = api.objects[("ns", "tremor-fault-abc123")]["metadata"]["labels"]
    assert labels["tremor.dev/state"] == "recovering"


def test_configmap_store_delete_tolerates_missing() -> None:
    api = FakeConfigMapApi()
    store = ConfigMapStore(api, "ns")
    store.delete("nothing")
    store.create(_entry())
    store.delete("abc123")
    assert store.list() == []


def test_configmap_store_wraps_api_errors() -> None:
    class Broken(FakeConfigMapApi):
        def create_namespaced_config_map(self, namespace: str, body: object, **_: object) -> None:
            raise RuntimeError("forbidden")

    with pytest.raises(LedgerError, match="forbidden"):
        ConfigMapStore(Broken(), "ns").create(_entry())


def test_configmap_store_skips_unreadable_entries() -> None:
    api = FakeConfigMapApi()
    store = ConfigMapStore(api, "ns")
    store.create(_entry())
    api.objects[("ns", "tremor-fault-abc123")]["data"][DATA_KEY] = "{not json"
    with pytest.raises(LedgerError, match="tremor-fault-abc123"):
        store.list()
