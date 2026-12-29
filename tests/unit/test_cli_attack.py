"""The attack-step branch of tremor run refuses before it touches a cluster."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tremor.cli import EXIT_USAGE, _run_attack_step


def _args(tmp_path: Path, *, approved: bool) -> Namespace:
    return Namespace(file=str(tmp_path / "x.yaml"), report_dir=str(tmp_path), approved=approved)


def test_an_attack_step_needs_approval(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    exp = SimpleNamespace(fault=SimpleNamespace(step="list-secrets"))
    code = _run_attack_step(exp, _args(tmp_path, approved=False))  # type: ignore[arg-type]
    assert code == EXIT_USAGE
    assert "needs --approved" in capsys.readouterr().err


def test_an_attack_step_needs_the_decoy_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TREMOR_DECOY_TOKEN_FILE", raising=False)
    exp = SimpleNamespace(fault=SimpleNamespace(step="list-secrets"))
    code = _run_attack_step(exp, _args(tmp_path, approved=True))  # type: ignore[arg-type]
    assert code == EXIT_USAGE
    assert "TREMOR_DECOY_TOKEN_FILE" in capsys.readouterr().err
