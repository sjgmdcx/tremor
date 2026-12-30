"""The attack-step branch of tremor run refuses before it touches a cluster."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from tremor import cli
from tremor.changewindow import ChangeWindowSettings
from tremor.cli import EXIT_USAGE, _run_attack_step


def _args(tmp_path: Path, *, approved: bool) -> Namespace:
    return Namespace(
        file=str(tmp_path / "x.yaml"),
        report_dir=str(tmp_path),
        approved=approved,
        approvals_dir=str(tmp_path),
        dry_run=False,
    )


def _approved(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pass the approval checks, so the tests reach the checks that come after them."""
    monkeypatch.setattr(cli, "require_approval", lambda _f, _d: SimpleNamespace(approved_by="s"))
    config = SimpleNamespace(
        approvals=SimpleNamespace(allows=lambda _who: True),
        change_windows=ChangeWindowSettings(),
        allowed_contexts=[],
    )
    monkeypatch.setattr(cli, "_tool_config_or_none", lambda: config)


def _exp(namespace: str = "range") -> SimpleNamespace:
    from tremor.schema import AttackStepFault

    return SimpleNamespace(
        fault=AttackStepFault(type="attack-step", step="list-secrets"),
        blast_radius=SimpleNamespace(namespace=namespace),
        duration_seconds=30,
        restore=SimpleNamespace(timeout_seconds=90),
    )


def test_an_attack_step_needs_approval(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    exp = SimpleNamespace(fault=SimpleNamespace(step="list-secrets"))
    code = _run_attack_step(exp, _args(tmp_path, approved=False))  # type: ignore[arg-type]
    assert code == EXIT_USAGE
    assert "needs --approved" in capsys.readouterr().err


def test_an_attack_step_needs_a_control_namespace_before_touching_a_cluster(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _approved(monkeypatch)
    monkeypatch.delenv("TREMOR_ATTACK_CONTROL_NAMESPACE", raising=False)
    code = _run_attack_step(_exp(), _args(tmp_path, approved=True))  # type: ignore[arg-type]
    assert code == EXIT_USAGE
    assert "TREMOR_ATTACK_CONTROL_NAMESPACE" in capsys.readouterr().err


def test_an_attack_step_refuses_without_probe_targets_before_touching_a_cluster(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _approved(monkeypatch)
    monkeypatch.setenv("TREMOR_ATTACK_CONTROL_NAMESPACE", "control")
    monkeypatch.setenv("TREMOR_PROBE_IMAGE", "probe:latest")
    monkeypatch.delenv("TREMOR_ATTACK_PROBES", raising=False)
    code = _run_attack_step(_exp(), _args(tmp_path, approved=True))  # type: ignore[arg-type]
    assert code == EXIT_USAGE
    assert "no probe targets" in capsys.readouterr().err


def test_the_decoy_range_has_an_undoer_for_tremor_recover() -> None:
    from tremor.cli import build_undoers
    from tremor.decoy_setup import DECOY_UNDO_KIND

    assert DECOY_UNDO_KIND in build_undoers(None)


def test_attack_judge_writes_the_judged_report_from_the_artex_address(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from tremor.cli import main

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, *args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        report = tmp_path / "attack-x.json"
        report.write_text(
            json.dumps(
                {
                    "namespace": "range",
                    "startedAt": "2026-12-29T10:00:00Z",
                    "finishedAt": "2026-12-29T10:00:30Z",
                    "steps": [
                        {"step": "check-own-permissions", "status": 201, "outcome": "allowed"}
                    ],
                    "skipped": [],
                }
            ),
            encoding="utf-8",
        )
        url = f"http://127.0.0.1:{server.server_port}"
        code = main(["attack-judge", str(report), "--artex", url])
    finally:
        server.shutdown()
        server.server_close()
    assert code == 1  # the expected rule stayed silent, so the run is refuted
    assert "refuted" in capsys.readouterr().out
    judged = json.loads((tmp_path / "attack-x.judged.json").read_text(encoding="utf-8"))
    assert judged["verdict"] == "refuted"


def test_install_sensor_refuses_without_approved(capsys: pytest.CaptureFixture[str]) -> None:
    from tremor.cli import main

    code = main(["attack-install-sensor", "range"])
    assert code == EXIT_USAGE
    out = capsys.readouterr()
    assert "approved" in out.err
    assert "helm install" not in out.out


def test_install_sensor_only_prints_never_applies(capsys: pytest.CaptureFixture[str]) -> None:
    from tremor.cli import main

    code = main(["attack-install-sensor", "range", "--approved"])
    assert code == 0
    out = capsys.readouterr().out
    assert "helm install" in out
    assert "range" in out
    assert "privileged" in out
