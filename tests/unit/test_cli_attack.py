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
