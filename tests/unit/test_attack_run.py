"""Feature B: reading probe targets and namespace labels, and running one attack experiment."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tremor.attack_guard import GuardError
from tremor.attack_run import (
    namespace_labels,
    parse_probe_targets,
    run_attack_experiment,
)

GROUP = "tremor.example.github.io"


def test_probe_targets_parse_name_host_and_port() -> None:
    targets = parse_probe_targets("internet=1.1.1.1:443, host=10.0.2.2:22")
    assert targets == [("internet", "1.1.1.1", 443), ("host", "10.0.2.2", 22)]


def test_probe_targets_refuse_a_bad_entry() -> None:
    with pytest.raises(ValueError, match="name=host:port"):
        parse_probe_targets("no-port-here")


def test_no_probe_targets_means_no_isolation_and_so_no_run() -> None:
    assert parse_probe_targets("") == []


def test_namespace_labels_are_read_from_the_namespace_object() -> None:
    body = json.dumps({"metadata": {"labels": {f"{GROUP}/attack-range": "decoys"}}})

    def send(method: str, path: str, body_in: object) -> tuple[int, str]:
        assert (method, path) == ("GET", "/api/v1/namespaces/range")
        return 200, body

    assert namespace_labels(send, "range") == {f"{GROUP}/attack-range": "decoys"}


def test_a_failed_namespace_read_gives_no_labels_so_the_guard_refuses() -> None:
    def send(method: str, path: str, body_in: object) -> tuple[int, str]:
        return 403, ""

    assert namespace_labels(send, "range") == {}


def test_running_an_experiment_refuses_without_probe_targets(tmp_path: Path) -> None:
    calls: list[str] = []

    def send(method: str, path: str, body: object) -> tuple[int, str]:
        calls.append(path)
        return 403, ""

    with pytest.raises(GuardError):
        run_attack_experiment(
            "list-secrets",
            "range",
            send=send,
            api_group=GROUP,
            labels={"tremor.example.github.io/attack-range": "decoys"},
            experiment="list-secrets-check",
            report_dir=tmp_path,
            network_log=tmp_path / "network.jsonl",
            probe=lambda: ([], []),
        )
    assert calls == []
    assert not (tmp_path / "attack-list-secrets-check.json").exists()
