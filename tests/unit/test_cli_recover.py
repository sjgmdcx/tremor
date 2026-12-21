"""``tremor run`` with the fault ledger, and ``tremor recover``."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tremor import cli
from tremor.engines.base import UndoAction
from tremor.ledger import EntryState, LedgerEntry

from .fakes import FakeClock, FakeEngine, FakeProber
from .ledger_fakes import MemoryStore

LONG_AGO = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _fake_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": FakeEngine())
    monkeypatch.setattr(cli, "build_prober", lambda: FakeProber())


def _orphan(store: MemoryStore, run_id: str = "deadbeef0001", *actions: UndoAction) -> None:
    store.create(
        LedgerEntry(
            run_id=run_id,
            experiment="old-run",
            engine="kubernetes",
            fault_type="node-cordon",
            context="kind-x",
            holder="pod/tremor-run-abc",
            opened_at=LONG_AGO,
            expires_at=LONG_AGO + timedelta(minutes=5),
            actions=list(actions),
        )
    )


UNCORDON = UndoAction(
    kind="uncordon",
    label="uncordon worker-1",
    manual="kubectl uncordon worker-1",
    params={"node": "worker-1", "runId": "deadbeef0001"},
)


def _undoers(
    monkeypatch: pytest.MonkeyPatch, result: str = "undone", seen: list[str] | None = None
) -> list[str]:
    calls = seen if seen is not None else []

    def undo(action: UndoAction) -> tuple[str, str]:
        calls.append(action.label)
        if result == "raise":
            raise RuntimeError("apiserver said no")
        return result, "done"

    monkeypatch.setattr(cli, "build_undoers", lambda context: {"uncordon": undo})
    return calls


# --- tremor run --------------------------------------------------------------------


def test_run_writes_and_closes_ledger_entry(
    experiment_file: Path, tmp_path: Path, _memory_ledger: MemoryStore
) -> None:
    out = tmp_path / "reports"
    code = cli.main(["run", str(experiment_file), "--report-dir", str(out), "--yes"])
    assert code == 0
    assert _memory_ledger.writes[0].startswith("create ")
    assert _memory_ledger.writes[-1].startswith("delete ")
    (record,) = out.rglob("report.json")
    data = json.loads(record.read_text(encoding="utf-8"))
    assert data["ledger"]["state"] == "closed"
    assert data["runId"]


def test_run_refuses_while_an_orphaned_fault_is_open(
    experiment_file: Path,
    tmp_path: Path,
    _memory_ledger: MemoryStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(_memory_ledger, "deadbeef0001", UNCORDON)
    code = cli.main(["run", str(experiment_file), "--report-dir", str(tmp_path), "--yes"])
    assert code == 2
    err = capsys.readouterr().err
    assert "deadbeef0001" in err
    assert "tremor recover" in err
    assert [w for w in _memory_ledger.writes if not w.startswith("create deadbeef")] == []


def test_run_refuses_when_the_ledger_cannot_be_read(
    experiment_file: Path,
    tmp_path: Path,
    _memory_ledger: MemoryStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _memory_ledger.fail_list = True
    code = cli.main(["run", str(experiment_file), "--report-dir", str(tmp_path), "--yes"])
    assert code == 2
    assert "fault ledger" in capsys.readouterr().err


def test_dry_run_does_not_need_the_ledger(
    experiment_file: Path, tmp_path: Path, _memory_ledger: MemoryStore
) -> None:
    _memory_ledger.fail_list = True
    code = cli.main(
        ["run", str(experiment_file), "--report-dir", str(tmp_path), "--yes", "--dry-run"]
    )
    assert code == 0
    assert _memory_ledger.writes == []


def test_run_passes_the_ledger_namespace(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str | None, str]] = []
    store = MemoryStore()

    def build(context: str | None, namespace: str) -> MemoryStore:
        seen.append((context, namespace))
        return store

    monkeypatch.setattr(cli, "build_ledger_store", build)
    cli.main(
        [
            "run",
            str(experiment_file),
            "--report-dir",
            str(tmp_path),
            "--yes",
            "--context",
            "kind-x",
            "--ledger-namespace",
            "tremor-system",
        ]
    )
    assert seen == [("kind-x", "tremor-system")]


def test_ledger_namespace_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("TREMOR_LEDGER_NAMESPACE", raising=False)
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    assert cli.default_ledger_namespace() == "default"
    monkeypatch.setenv("TREMOR_LEDGER_NAMESPACE", "chaos")
    assert cli.default_ledger_namespace() == "chaos"


def test_json_summary_carries_run_id_and_ledger_state(
    experiment_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cli.main(["run", str(experiment_file), "--report-dir", str(tmp_path), "--yes", "--json"])
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary["ledgerState"] == "closed"
    assert len(summary["runId"]) == 12


# --- tremor recover ------------------------------------------------------------------


def test_recover_undoes_orphans_and_reports(
    _memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(_memory_ledger, "deadbeef0001", UNCORDON)
    calls = _undoers(monkeypatch)
    assert cli.main(["recover", "--by", "simon"]) == 0
    assert calls == ["uncordon worker-1"]
    out = capsys.readouterr().out
    assert "deadbeef0001" in out
    assert "recovered" in out
    (stored,) = _memory_ledger.list()
    assert stored.entry.state is EntryState.RECOVERED
    assert stored.entry.recovered_by == "simon"


def test_recover_with_nothing_open(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["recover"]) == 0
    assert "no open faults" in capsys.readouterr().out


def test_recover_failure_exits_nonzero_and_prints_manual_step(
    _memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(_memory_ledger, "deadbeef0001", UNCORDON)
    _undoers(monkeypatch, result="raise")
    assert cli.main(["recover"]) == 1
    out = capsys.readouterr()
    assert "kubectl uncordon worker-1" in out.out + out.err
    assert _memory_ledger.list()[0].entry.state is EntryState.OPEN


def test_recover_dry_run_changes_nothing(
    _memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(_memory_ledger, "deadbeef0001", UNCORDON)
    calls = _undoers(monkeypatch)
    assert cli.main(["recover", "--dry-run"]) == 0
    assert calls == []
    assert "would recover" in capsys.readouterr().out


def test_recover_json(
    _memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(_memory_ledger, "deadbeef0001", UNCORDON)
    _undoers(monkeypatch)
    assert cli.main(["recover", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ledger"]
    assert data["results"][0]["runId"] == "deadbeef0001"
    assert data["results"][0]["decision"] == "recovered"
    assert data["results"][0]["outcomes"][0]["result"] == "undone"


def test_recover_force_needs_run_id(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["recover", "--force"]) == 2
    assert "--run-id" in capsys.readouterr().err


def test_recover_list_shows_entries_without_changing_them(
    _memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(_memory_ledger, "deadbeef0001", UNCORDON)
    calls = _undoers(monkeypatch)
    assert cli.main(["recover", "--list"]) == 0
    out = capsys.readouterr().out
    assert "deadbeef0001" in out
    assert "orphaned" in out
    assert calls == []


def test_recover_prune_deletes_recovered_entries(
    _memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _orphan(_memory_ledger, "deadbeef0001", UNCORDON)
    _undoers(monkeypatch)
    cli.main(["recover"])
    assert cli.main(["recover", "--prune"]) == 0
    assert _memory_ledger.list() == []


def test_recover_when_the_ledger_is_unreachable(
    _memory_ledger: MemoryStore, capsys: pytest.CaptureFixture[str]
) -> None:
    _memory_ledger.fail_list = True
    assert cli.main(["recover"]) == 1
    assert "fault ledger" in capsys.readouterr().err
