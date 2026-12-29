"""An attack run probes, logs and checks before any step is sent."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tremor.attack_guard import GuardError, Probe
from tremor.attack_run import run_attack_experiment

GROUP = "tremor.example.github.io"
LABELS = {f"{GROUP}/attack-range": "decoys"}


def _send_recorder(sent: list[str]) -> Any:
    def send(method: str, path: str, body: Any) -> tuple[int, str]:
        sent.append(f"{method} {path}")
        return 403, ""

    return send


def _run(tmp_path: Path, sent: list[str], decoy: list[Probe], control: list[Probe]) -> Path:
    return run_attack_experiment(
        "list-secrets",
        "range",
        send=_send_recorder(sent),
        api_group=GROUP,
        labels=LABELS,
        experiment="demo",
        report_dir=tmp_path,
        network_log=tmp_path / "network.jsonl",
        probe=lambda: (decoy, control),
    )


def test_a_failed_isolation_check_sends_nothing_but_still_logs_the_attempts(tmp_path: Path) -> None:
    sent: list[str] = []
    decoy = [Probe("internet", "1.1.1.1", 443, "reachable")]
    control = [Probe("internet", "1.1.1.1", 443, "reachable")]
    with pytest.raises(GuardError):
        _run(tmp_path, sent, decoy, control)
    assert sent == []
    lines = (tmp_path / "network.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2


def test_a_passing_run_writes_the_report_and_logs_every_probe(tmp_path: Path) -> None:
    sent: list[str] = []
    decoy = [Probe("internet", "1.1.1.1", 443, "unreachable")]
    control = [Probe("internet", "1.1.1.1", 443, "reachable")]
    path = _run(tmp_path, sent, decoy, control)
    assert path.name == "attack-demo.json"
    assert sent == ["GET /api/v1/namespaces/range/secrets"]
    assert len((tmp_path / "network.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_an_unlabelled_namespace_is_refused_before_any_probe_pod_is_made(tmp_path: Path) -> None:
    called: list[bool] = []

    def probe() -> tuple[list[Probe], list[Probe]]:
        called.append(True)
        return [], []

    with pytest.raises(GuardError, match="attack-range"):
        run_attack_experiment(
            "list-secrets",
            "range",
            send=_send_recorder([]),
            api_group=GROUP,
            labels={},
            experiment="demo",
            report_dir=tmp_path,
            network_log=tmp_path / "network.jsonl",
            probe=probe,
        )
    assert called == []
