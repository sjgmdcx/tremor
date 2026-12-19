from __future__ import annotations

from pathlib import Path

import pytest

from tremor import cli

from .fakes import FakeEngine


def test_validate_ok(experiment_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["validate", str(experiment_file)]) == 0
    assert "demo-survives-pod-loss" in capsys.readouterr().out


def test_validate_bad_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("kind: Experiment\n", encoding="utf-8")
    assert cli.main(["validate", str(bad)]) == 2
    assert "invalid" in capsys.readouterr().err.lower()


def test_run_writes_report(
    experiment_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "build_engine", lambda context: FakeEngine())
    monkeypatch.setattr(cli, "_sleep", lambda _: None)
    out = tmp_path / "reports"

    code = cli.main(["run", str(experiment_file), "--report-dir", str(out), "--yes"])

    assert code == 0
    assert list(out.rglob("report.json"))
    assert list(out.rglob("report.md"))
    assert "completed" in capsys.readouterr().out


def test_run_without_yes_refuses_on_non_tty(
    experiment_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "build_engine", lambda context: FakeEngine())
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    assert cli.main(["run", str(experiment_file)]) == 2
    assert "--yes" in capsys.readouterr().err


def test_failed_run_exit_code(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "build_engine", lambda context: FakeEngine(fail_inject=True))
    monkeypatch.setattr(cli, "_sleep", lambda _: None)

    code = cli.main(
        ["run", str(experiment_file), "--report-dir", str(tmp_path), "--yes"]
    )

    assert code == 1
