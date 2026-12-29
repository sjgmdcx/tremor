"""Feature B: the attack run writes its record into the report directory."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tremor.attack_report import write_attack_report


def _record() -> dict[str, object]:
    return {
        "namespace": "range",
        "isolation": "nothing reachable",
        "steps": [{"step": "list-secrets", "status": 403, "outcome": "refused"}],
        "skipped": [],
    }


def test_the_report_is_written_with_schema_version_and_the_record(tmp_path: Path) -> None:
    path = write_attack_report(
        _record(), tmp_path, experiment="list-secrets-check", network_log=tmp_path / "n.jsonl"
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schemaVersion"] == 1
    assert data["experiment"] == "list-secrets-check"
    assert data["steps"][0]["outcome"] == "refused"
    assert data["networkLog"].endswith("n.jsonl")


def test_the_report_never_holds_a_token(tmp_path: Path) -> None:
    record = _record()
    record["bearer"] = "x"  # a credential-like key, refused whatever its value
    with pytest.raises(ValueError, match="credential-like"):
        write_attack_report(record, tmp_path, experiment="x", network_log=tmp_path / "n.jsonl")


def test_the_experiment_name_must_be_a_plain_file_name(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="plain lowercase name"):
        write_attack_report(_record(), tmp_path, experiment="../escape", network_log=tmp_path / "n")


def test_a_run_writes_its_report_and_returns_its_path(tmp_path: Path) -> None:
    from tremor.attack_guard import Probe
    from tremor.attack_report import run_and_report

    def send(method: str, path: str, body: object) -> tuple[int, str]:
        return 403, ""

    labels = {"tremor.example.github.io/attack-range": "decoys"}
    path = run_and_report(
        "list-secrets",
        send,
        "range",
        labels,
        api_group="tremor.example.github.io",
        decoy=[Probe("the internet", "1.1.1.1", 443, "unreachable")],
        control=[Probe("the internet", "1.1.1.1", 443, "reachable")],
        experiment="list-secrets-check",
        report_dir=tmp_path,
        network_log=tmp_path / "network.jsonl",
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["steps"] == [{"step": "list-secrets", "status": 403, "outcome": "refused"}]
    assert data["networkLog"].endswith("network.jsonl")
