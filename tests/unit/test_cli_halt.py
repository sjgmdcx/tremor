"""``tremor halt``, ``tremor resume`` and what a run does while the switch is on."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tremor import cli
from tremor.killswitch import HaltFlag, KillSwitchError
from tremor.ledger import LedgerEntry

from .fakes import FakeClock, FakeEngine, FakeProber
from .killswitch_fakes import MemorySwitch
from .ledger_fakes import MemoryStore


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> FakeEngine:
    clock = FakeClock()
    engine = FakeEngine()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": engine)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    return engine


def _live_run(store: MemoryStore) -> None:
    now = datetime.now(timezone.utc)
    store.create(
        LedgerEntry(
            run_id="cafe00000001",
            experiment="shop-pod-loss",
            engine="kubernetes",
            fault_type="pod-delete",
            context="kind-x",
            holder="pod/x",
            opened_at=now,
            expires_at=now + timedelta(minutes=5),
        )
    )


def test_halt_records_who_and_why(
    memory_switch: MemorySwitch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["halt", "--reason", "checkout is down", "--by", "alice"]) == 0
    assert memory_switch.flag is not None
    assert memory_switch.flag.reason == "checkout is down"
    assert memory_switch.flag.by == "alice"
    assert memory_switch.flag.at is not None
    assert memory_switch.location in capsys.readouterr().out


def test_halt_names_the_runs_it_will_stop(
    memory_ledger: MemoryStore, capsys: pytest.CaptureFixture[str]
) -> None:
    _live_run(memory_ledger)
    assert cli.main(["halt"]) == 0
    assert "shop-pod-loss" in capsys.readouterr().out


def test_halt_warns_when_no_run_is_recorded_there(capsys: pytest.CaptureFixture[str]) -> None:
    """The wrong namespace would stop nothing, so say which runs it covers."""
    assert cli.main(["halt"]) == 0
    captured = capsys.readouterr()
    assert "no run in progress" in captured.err
    assert "--ledger-namespace" in captured.err


def test_halt_still_works_when_the_ledger_cannot_be_read(
    memory_ledger: MemoryStore, memory_switch: MemorySwitch
) -> None:
    memory_ledger.fail_list = True
    assert cli.main(["halt"]) == 0
    assert memory_switch.flag is not None


def test_halt_works_with_a_broken_tool_config(
    memory_switch: MemorySwitch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("nonsense: true\n", encoding="utf-8")
    bad.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(bad))
    assert cli.main(["halt"]) == 0
    assert memory_switch.flag is not None


def test_halt_failure_is_loud(
    memory_switch: MemorySwitch, capsys: pytest.CaptureFixture[str]
) -> None:
    memory_switch.error = KillSwitchError("forbidden")
    assert cli.main(["halt"]) == 1
    err = capsys.readouterr().err
    assert "NOT on" in err
    assert "kubectl" in err


def test_status_exit_code_and_json(
    memory_switch: MemorySwitch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["halt", "--status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["halted"] is False
    memory_switch.flag = HaltFlag(reason="r", by="b")
    assert cli.main(["halt", "--status", "--json"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert (body["halted"], body["reason"], body["by"]) == (True, "r", "b")


def test_resume_clears_it(memory_switch: MemorySwitch, capsys: pytest.CaptureFixture[str]) -> None:
    memory_switch.flag = HaltFlag(reason="r")
    assert cli.main(["resume"]) == 0
    assert memory_switch.flag is None
    assert cli.main(["resume"]) == 0
    assert "already off" in capsys.readouterr().out


def test_run_is_refused_while_halted(
    engine: FakeEngine,
    memory_switch: MemorySwitch,
    experiment_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    memory_switch.flag = HaltFlag(reason="incident", by="alice")
    code = cli.main(["run", str(experiment_file), "--yes", "--report-dir", str(tmp_path / "r")])
    assert code == 2
    assert "incident" in capsys.readouterr().err
    assert engine.calls == []


def test_run_is_refused_when_the_switch_cannot_be_read(
    engine: FakeEngine,
    memory_switch: MemorySwitch,
    experiment_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    memory_switch.error = KillSwitchError("forbidden")
    code = cli.main(["run", str(experiment_file), "--yes", "--report-dir", str(tmp_path / "r")])
    assert code == 2
    assert "forbidden" in capsys.readouterr().err
    assert engine.calls == []


def test_dry_run_does_not_need_the_switch(
    engine: FakeEngine, memory_switch: MemorySwitch, experiment_file: Path, tmp_path: Path
) -> None:
    memory_switch.flag = HaltFlag()
    args = ["run", str(experiment_file), "--dry-run", "--report-dir", str(tmp_path / "r")]
    assert cli.main(args) == 0


def test_a_halted_run_never_passes_expect_aborted(
    engine: FakeEngine, memory_switch: MemorySwitch, experiment_file: Path, tmp_path: Path
) -> None:
    """--expect aborted tests an abort condition. A person stopping the run is not that."""
    memory_switch.on_after_reads = 3
    args = ["run", str(experiment_file), "--yes", "--expect", "aborted"]
    assert cli.main([*args, "--report-dir", str(tmp_path / "r")]) == 1
    assert "restore" in engine.calls
