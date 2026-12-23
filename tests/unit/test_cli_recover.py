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
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())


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
    experiment_file: Path, tmp_path: Path, memory_ledger: MemoryStore
) -> None:
    out = tmp_path / "reports"
    code = cli.main(["run", str(experiment_file), "--report-dir", str(out), "--yes"])
    assert code == 0
    assert memory_ledger.writes[0].startswith("create ")
    assert memory_ledger.writes[-1].startswith("delete ")
    (record,) = out.rglob("report.json")
    data = json.loads(record.read_text(encoding="utf-8"))
    assert data["ledger"]["state"] == "closed"
    assert data["runId"]


def test_run_refuses_while_an_orphaned_fault_is_open(
    experiment_file: Path,
    tmp_path: Path,
    memory_ledger: MemoryStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(memory_ledger, "deadbeef0001", UNCORDON)
    code = cli.main(["run", str(experiment_file), "--report-dir", str(tmp_path), "--yes"])
    assert code == 2
    err = capsys.readouterr().err
    assert "deadbeef0001" in err
    assert "tremor recover" in err
    assert [w for w in memory_ledger.writes if not w.startswith("create deadbeef")] == []


def test_run_refuses_when_the_ledger_cannot_be_read(
    experiment_file: Path,
    tmp_path: Path,
    memory_ledger: MemoryStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    memory_ledger.fail_list = True
    code = cli.main(["run", str(experiment_file), "--report-dir", str(tmp_path), "--yes"])
    assert code == 2
    assert "fault ledger" in capsys.readouterr().err


def test_dry_run_does_not_need_the_ledger(
    experiment_file: Path, tmp_path: Path, memory_ledger: MemoryStore
) -> None:
    memory_ledger.fail_list = True
    code = cli.main(
        ["run", str(experiment_file), "--report-dir", str(tmp_path), "--yes", "--dry-run"]
    )
    assert code == 0
    assert memory_ledger.writes == []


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
    memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(memory_ledger, "deadbeef0001", UNCORDON)
    calls = _undoers(monkeypatch)
    assert cli.main(["recover", "--by", "simon"]) == 0
    assert calls == ["uncordon worker-1"]
    out = capsys.readouterr().out
    assert "deadbeef0001" in out
    assert "recovered" in out
    (stored,) = memory_ledger.list()
    assert stored.entry.state is EntryState.RECOVERED
    assert stored.entry.recovered_by == "simon"


def test_recover_with_nothing_open(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["recover"]) == 0
    assert "no open faults" in capsys.readouterr().out


def test_recover_failure_exits_nonzero_and_prints_manual_step(
    memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(memory_ledger, "deadbeef0001", UNCORDON)
    _undoers(monkeypatch, result="raise")
    assert cli.main(["recover"]) == 1
    out = capsys.readouterr()
    assert "kubectl uncordon worker-1" in out.out + out.err
    assert memory_ledger.list()[0].entry.state is EntryState.OPEN


def test_recover_dry_run_changes_nothing(
    memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(memory_ledger, "deadbeef0001", UNCORDON)
    calls = _undoers(monkeypatch)
    assert cli.main(["recover", "--dry-run"]) == 0
    assert calls == []
    assert "would recover" in capsys.readouterr().out


def test_recover_json(
    memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(memory_ledger, "deadbeef0001", UNCORDON)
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
    memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _orphan(memory_ledger, "deadbeef0001", UNCORDON)
    calls = _undoers(monkeypatch)
    assert cli.main(["recover", "--list"]) == 0
    out = capsys.readouterr().out
    assert "deadbeef0001" in out
    assert "orphaned" in out
    assert calls == []


def test_recover_prune_deletes_recovered_entries(
    memory_ledger: MemoryStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _orphan(memory_ledger, "deadbeef0001", UNCORDON)
    _undoers(monkeypatch)
    cli.main(["recover"])
    assert cli.main(["recover", "--prune"]) == 0
    assert memory_ledger.list() == []


def test_recover_when_the_ledger_is_unreachable(
    memory_ledger: MemoryStore, capsys: pytest.CaptureFixture[str]
) -> None:
    memory_ledger.fail_list = True
    assert cli.main(["recover"]) == 1
    assert "fault ledger" in capsys.readouterr().err


# --- tool config ---------------------------------------------------------------------


def _write_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    path = tmp_path / "tremor.yaml"
    path.write_text(body, encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(path))


def test_ledger_namespace_from_tool_config(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TREMOR_LEDGER_NAMESPACE", raising=False)
    _write_config(tmp_path, monkeypatch, "ledger:\n  namespace: tremor-system\n")
    seen: list[str] = []
    store = MemoryStore()

    def build(context: str | None, namespace: str) -> MemoryStore:
        seen.append(namespace)
        return store

    monkeypatch.setattr(cli, "build_ledger_store", build)
    cli.main(["run", str(experiment_file), "--report-dir", str(tmp_path / "r"), "--yes"])
    cli.main(["recover"])
    assert seen == ["tremor-system", "tremor-system"]


def test_flag_and_env_override_tool_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_config(tmp_path, monkeypatch, "ledger:\n  namespace: from-config\n")
    seen: list[str] = []

    def build(context: str | None, namespace: str) -> MemoryStore:
        seen.append(namespace)
        return MemoryStore()

    monkeypatch.setattr(cli, "build_ledger_store", build)
    monkeypatch.setenv("TREMOR_LEDGER_NAMESPACE", "from-env")
    cli.main(["recover"])
    cli.main(["recover", "--ledger-namespace", "from-flag"])
    assert seen == ["from-env", "from-flag"]


def test_recover_still_works_with_a_broken_tool_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TREMOR_LEDGER_NAMESPACE", raising=False)
    _write_config(tmp_path, monkeypatch, "notAKey: 1\n")
    assert cli.main(["recover"]) == 0
    err = capsys.readouterr().err
    assert "tool config" in err


def test_invalid_ledger_namespace_is_refused(tmp_path: Path) -> None:
    from tremor.toolconfig import ToolConfigError, load_tool_config

    path = tmp_path / "tremor.yaml"
    path.write_text("ledger:\n  namespace: Not_A_Namespace\n", encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(ToolConfigError):
        load_tool_config(path)


def test_config_check_shows_ledger_namespace(tmp_path: Path) -> None:
    from tremor.configcheck import summary
    from tremor.toolconfig import ToolConfig

    config = ToolConfig.model_validate({"ledger": {"namespace": "tremor-system"}})
    assert "fault ledger namespace: tremor-system" in summary(config)
    assert "fault ledger namespace: default rules" in summary(ToolConfig())
