"""The probe pods run inside the namespace they probe from, and their output is parsed strictly."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
from typing import Any

import pytest

from tremor.attack_guard import GuardError
from tremor.attack_probe_pod import (
    POLICY_SETTLE_SECONDS,
    PROBE_SCRIPT,
    probe_pod_manifest,
    run_probe_pod,
)
from tremor.attack_setup import PROBE_SA

TARGETS = [("internet", "1.1.1.1", 443)]


def test_probe_pod_runs_the_script_with_no_token_and_no_rights() -> None:
    pod = probe_pod_manifest("range", "tremor-probe-decoy-abc", "example/python:3", TARGETS)
    spec = pod["spec"]
    assert spec["serviceAccountName"] == PROBE_SA
    assert spec["automountServiceAccountToken"] is False
    assert spec["restartPolicy"] == "Never"
    container = spec["containers"][0]
    assert container["image"] == "example/python:3"
    assert container["command"][:2] == ["python3", "-c"]
    assert container["command"][2] == PROBE_SCRIPT
    assert container["securityContext"]["privileged"] is False
    assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}


class FakeCore:
    """Records calls and returns a fixed phase and log text."""

    def __init__(self, phase: str, logs: str) -> None:
        self.phase = phase
        self.logs = logs
        self.created: list[dict[str, Any]] = []
        self.deleted: list[str] = []

    def create_namespaced_pod(self, namespace: str, body: dict[str, Any]) -> None:
        assert namespace == "range"
        self.created.append(body)

    def read_namespaced_pod(self, name: str, namespace: str) -> Any:
        class Status:
            phase = self.phase

        class Pod:
            status = Status()

        return Pod()

    def read_namespaced_pod_log(self, name: str, namespace: str) -> str:
        return self.logs

    def delete_namespaced_pod(self, name: str, namespace: str) -> None:
        self.deleted.append(name)


def test_run_probe_pod_returns_parsed_results_and_deletes_the_pod() -> None:
    core = FakeCore("Succeeded", '{"name": "internet", "status": "unreachable"}\n')
    probes = run_probe_pod(core, "range", image="example/python:3", targets=TARGETS, role="decoy")
    assert [(p.name, p.status) for p in probes] == [("internet", "unreachable")]
    assert core.deleted == [core.created[0]["metadata"]["name"]]


def test_run_probe_pod_refuses_when_the_pod_fails() -> None:
    core = FakeCore("Failed", "")
    with pytest.raises(GuardError, match="probe pod"):
        run_probe_pod(core, "range", image="example/python:3", targets=TARGETS, role="decoy")
    assert len(core.deleted) == 1


def _probe_a_listener_that_closes(after: float, *extra: str) -> str:
    """Run the probe script against a listener that stops accepting after ``after`` seconds,
    as a pod sees it when its network policy takes effect late. Returns the reported status."""
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]
    timer = threading.Timer(after, server.close)
    timer.start()
    try:
        out = subprocess.run(  # noqa: S603
            [
                sys.executable,
                "-I",
                "-c",
                PROBE_SCRIPT,
                json.dumps([["t", "127.0.0.1", port]]),
                *extra,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout
    finally:
        timer.cancel()
        server.close()
    return str(json.loads(out)["status"])


def test_the_probe_waits_for_a_policy_that_takes_effect_late() -> None:
    assert _probe_a_listener_that_closes(2.0, "10") == "unreachable"


def test_a_target_still_reached_when_the_wait_ends_is_reported_reachable() -> None:
    assert _probe_a_listener_that_closes(20.0, "2") == "reachable"


def test_only_the_decoy_probe_is_given_a_wait() -> None:
    decoy = probe_pod_manifest("range", "d", "img", TARGETS, settle_seconds=POLICY_SETTLE_SECONDS)
    control = probe_pod_manifest("control", "c", "img", TARGETS)
    assert decoy["spec"]["containers"][0]["command"][-1] == str(POLICY_SETTLE_SECONDS)
    assert control["spec"]["containers"][0]["command"][-1] == "0"
