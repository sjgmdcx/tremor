from __future__ import annotations

from pathlib import Path

import pytest

from tremor import cli

from .fakes import FakeClock, FakeEngine, FakeProber


@pytest.fixture(autouse=True)
def _fake_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)


def test_validate_ok(experiment_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["validate", str(experiment_file)]) == 0
    assert "demo-survives-pod-loss" in capsys.readouterr().out


def test_validate_bad_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("kind: Experiment\n", encoding="utf-8")
    assert cli.main(["validate", str(bad)]) == 2
    assert "invalid" in capsys.readouterr().err.lower()


def _patch(
    monkeypatch: pytest.MonkeyPatch, engine: FakeEngine, prober: FakeProber | None = None
) -> None:
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": engine)
    monkeypatch.setattr(cli, "build_prober", lambda *_: prober or FakeProber())


def test_run_writes_report_and_exits_zero_when_held(
    experiment_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch(monkeypatch, FakeEngine())
    out = tmp_path / "reports"

    code = cli.main(["run", str(experiment_file), "--report-dir", str(out), "--yes"])

    assert code == 0
    assert list(out.rglob("report.json"))
    assert list(out.rglob("report.md"))
    printed = capsys.readouterr().out
    assert "completed" in printed
    assert "held" in printed


def test_run_without_yes_refuses_on_non_tty(
    experiment_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch(monkeypatch, FakeEngine())
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    assert cli.main(["run", str(experiment_file)]) == 2
    assert "--yes" in capsys.readouterr().err


def test_failed_run_exit_code(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch(monkeypatch, FakeEngine(fail_inject=True))
    code = cli.main(["run", str(experiment_file), "--report-dir", str(tmp_path), "--yes"])
    assert code == 1


def test_aborted_run_exit_code(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch(monkeypatch, FakeEngine(), FakeProber(script={"demo-responds": [True, False]}))
    code = cli.main(["run", str(experiment_file), "--report-dir", str(tmp_path), "--yes"])
    assert code == 1


def test_expect_abort_flag_inverts_exit_code(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch(monkeypatch, FakeEngine(), FakeProber(script={"demo-responds": [True, False]}))
    code = cli.main(
        [
            "run",
            str(experiment_file),
            "--report-dir",
            str(tmp_path),
            "--yes",
            "--expect",
            "aborted",
        ]
    )
    assert code == 0


def test_engine_flag_selects_engine(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen: list[tuple[str | None, str]] = []

    def fake_build(context: str | None, name: str = "kubernetes") -> FakeEngine:
        chosen.append((context, name))
        return FakeEngine()

    monkeypatch.setattr(cli, "build_engine", fake_build)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())

    code = cli.main(
        [
            "run",
            str(experiment_file),
            "--engine",
            "chaos-mesh",
            "--context",
            "kind-x",
            "--report-dir",
            str(tmp_path),
            "--yes",
        ]
    )

    assert code == 0
    assert chosen == [("kind-x", "chaos-mesh")]


def test_engine_defaults_to_kubernetes(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen: list[str] = []

    def fake_build(context: str | None, name: str = "kubernetes") -> FakeEngine:
        chosen.append(name)
        return FakeEngine()

    monkeypatch.setattr(cli, "build_engine", fake_build)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    cli.main(["run", str(experiment_file), "--report-dir", str(tmp_path), "--yes"])
    assert chosen == ["kubernetes"]


def test_unknown_engine_rejected(experiment_file: Path) -> None:
    with pytest.raises(SystemExit):
        cli.main(["run", str(experiment_file), "--engine", "nope", "--yes"])


def test_build_engine_rejects_unknown_name() -> None:
    with pytest.raises(ValueError, match="unknown engine"):
        cli.build_engine(None, "nope")


def test_completed_dry_run_exits_zero(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch(monkeypatch, FakeEngine())
    code = cli.main(["run", str(experiment_file), "--dry-run", "--report-dir", str(tmp_path)])
    assert code == 0


def test_dry_run_that_is_not_steady_exits_nonzero(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch(monkeypatch, FakeEngine(), FakeProber(script={"demo-responds": [False]}))
    code = cli.main(["run", str(experiment_file), "--dry-run", "--report-dir", str(tmp_path)])
    assert code == 1


def test_run_records_context_expect_and_started_by(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    _patch(monkeypatch, FakeEngine())
    monkeypatch.delenv("TREMOR_STARTED_BY", raising=False)
    out = tmp_path / "reports"

    cli.main(
        [
            "run", str(experiment_file), "--report-dir", str(out), "--yes",
            "--context", "kind-tremor", "--expect", "aborted", "--started-by", "ci",
        ]
    )  # fmt: skip

    data = json.loads(next(out.rglob("report.json")).read_text(encoding="utf-8"))
    assert data["context"] == "kind-tremor"
    assert data["expect"] == "aborted"
    assert data["startedBy"] == "ci"


def test_started_by_falls_back_to_environment(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    _patch(monkeypatch, FakeEngine())
    monkeypatch.setenv("TREMOR_STARTED_BY", "console")
    out = tmp_path / "reports"

    cli.main(["run", str(experiment_file), "--report-dir", str(out), "--yes"])

    data = json.loads(next(out.rglob("report.json")).read_text(encoding="utf-8"))
    assert data["startedBy"] == "console"
