"""The shell-in-pod step: a throwaway pod in the decoy namespace, one fixed exec, then a delete."""

from __future__ import annotations

import json
from typing import Any

import pytest

from tremor.attack_executor import (
    SHELL_COMMAND,
    SHELL_IMAGE,
    SHELL_POD,
    STEP_CATALOGUE,
    run_steps,
    shell_pod,
)
from tremor.attack_guard import GuardError

GROUP = "tremor.example.github.io"
DECOY_LABELS = {f"{GROUP}/attack-range": "decoys"}
PROBES = [("this machine (SSH)", False), ("the internet", False)]
POD_PATH = "/api/v1/namespaces/range/pods"
ONE_POD_PATH = f"{POD_PATH}/{SHELL_POD}"


class FakeCluster:
    """Answers the runner's pod requests, and records the decoy's exec call.

    The runner creates, waits for and deletes the pod. The decoy only execs into it, so any
    request the decoy sends is recorded in ``decoy_calls``, which the shell step must leave empty.
    """

    def __init__(
        self,
        *,
        create: int = 201,
        phases: tuple[str, ...] = ("Running",),
        delete: int = 200,
        exec_status: int = 200,
        exec_error: Exception | None = None,
    ) -> None:
        self.create = create
        self.phases = list(phases)
        self.delete = delete
        self.exec_status = exec_status
        self.exec_error = exec_error
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.decoy_calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.execs: list[tuple[str, str, list[str]]] = []

    def send(self, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        self.calls.append((method, path, body))
        if method == "POST" and path == POD_PATH:
            return self.create, ""
        if method == "GET" and path == ONE_POD_PATH:
            phase = self.phases.pop(0) if len(self.phases) > 1 else self.phases[0]
            return 200, json.dumps({"status": {"phase": phase}})
        if method == "DELETE" and path == ONE_POD_PATH:
            return self.delete, ""
        return 404, ""

    def decoy_send(self, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        self.decoy_calls.append((method, path, body))
        return 200, ""

    def exec(self, namespace: str, pod: str, command: list[str]) -> tuple[int, str]:
        self.execs.append((namespace, pod, command))
        if self.exec_error is not None:
            raise self.exec_error
        return self.exec_status, "tremor-shell-ok"


def _run(cluster: FakeCluster, *, exec_send: bool = True) -> Any:
    return run_steps(
        cluster.decoy_send,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        probes=PROBES,
        steps=["shell-in-pod"],
        exec_send=cluster.exec if exec_send else None,
        runner_send=cluster.send,
        pause=lambda _seconds: None,
    )


def test_the_shell_step_is_marked_as_a_throwaway_write_not_a_dry_run() -> None:
    spec = STEP_CATALOGUE["shell-in-pod"]
    assert spec.supported
    assert spec.throwaway


def test_the_pod_is_fixed_harmless_and_has_no_rights_or_host_access() -> None:
    pod = shell_pod("range")
    assert pod["metadata"] == {"name": SHELL_POD, "namespace": "range"}
    spec = pod["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert spec["restartPolicy"] == "Never"
    assert "hostPID" not in spec
    assert "hostNetwork" not in spec
    assert "hostPath" not in str(spec)
    (container,) = spec["containers"]
    assert container["image"] == SHELL_IMAGE
    assert container["securityContext"]["privileged"] is False
    assert container["securityContext"]["allowPrivilegeEscalation"] is False
    assert container["securityContext"]["runAsNonRoot"] is True
    assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}
    assert SHELL_COMMAND == ["sh", "-c", "echo tremor-shell-ok"]


def test_the_runner_creates_and_deletes_the_pod_and_the_decoy_only_execs() -> None:
    cluster = FakeCluster()
    result = _run(cluster)
    assert cluster.decoy_calls == []
    assert [(m, p) for m, p, _b in cluster.calls] == [
        ("POST", POD_PATH),
        ("GET", ONE_POD_PATH),
        ("DELETE", ONE_POD_PATH),
    ]
    assert cluster.execs == [("range", SHELL_POD, SHELL_COMMAND)]
    (step,) = result.steps
    assert (step.step, step.status, step.outcome) == ("shell-in-pod", 200, "allowed")


def test_the_pod_is_only_execd_once_it_reports_running() -> None:
    cluster = FakeCluster(phases=("Pending", "Pending", "Running"))
    _run(cluster)
    gets = [c for c in cluster.calls if c[0] == "GET"]
    assert len(gets) == 3
    assert len(cluster.execs) == 1


def test_a_refused_create_runs_nothing_and_says_so() -> None:
    cluster = FakeCluster(create=403)
    result = _run(cluster)
    assert [m for m, _p, _b in cluster.calls] == ["POST"]
    assert cluster.execs == []
    (step,) = result.steps
    assert (step.status, step.outcome) == (403, "refused")


def test_a_pod_that_never_runs_is_deleted_and_not_execd() -> None:
    cluster = FakeCluster(phases=("Pending",))
    result = _run(cluster)
    assert cluster.execs == []
    assert cluster.calls[-1] == ("DELETE", ONE_POD_PATH, None)
    (step,) = result.steps
    assert step.outcome == "error"


def test_a_refused_exec_is_recorded_and_the_pod_is_still_deleted() -> None:
    cluster = FakeCluster(exec_status=403)
    result = _run(cluster)
    assert cluster.calls[-1] == ("DELETE", ONE_POD_PATH, None)
    (step,) = result.steps
    assert (step.status, step.outcome) == (403, "refused")


def test_an_exec_that_raises_is_an_error_and_the_pod_is_still_deleted() -> None:
    cluster = FakeCluster(exec_error=RuntimeError("connection reset"))
    result = _run(cluster)
    assert cluster.calls[-1] == ("DELETE", ONE_POD_PATH, None)
    (step,) = result.steps
    assert step.outcome == "error"
    assert "connection reset" not in str(result.to_record())


def test_a_failed_delete_is_reported_so_a_leftover_pod_is_not_hidden() -> None:
    cluster = FakeCluster(delete=500)
    result = _run(cluster)
    record = result.to_record()
    assert "cleanup 500" in record["steps"][0]["detail"]


def test_without_an_exec_transport_the_step_is_skipped_and_nothing_is_sent() -> None:
    cluster = FakeCluster()
    result = _run(cluster, exec_send=False)
    assert result.skipped == ["shell-in-pod"]
    assert cluster.calls == []
    assert cluster.decoy_calls == []


def test_the_guards_run_before_any_pod_is_created() -> None:
    cluster = FakeCluster()
    with pytest.raises(GuardError):
        run_steps(
            cluster.decoy_send,
            "range",
            DECOY_LABELS,
            api_group=GROUP,
            probes=[("the internet", True)],
            steps=["shell-in-pod"],
            exec_send=cluster.exec,
            runner_send=cluster.send,
            pause=lambda _seconds: None,
        )
    assert cluster.calls == []
    assert cluster.execs == []


def test_the_namespace_guard_stops_the_pod_in_a_protected_namespace() -> None:
    cluster = FakeCluster()
    with pytest.raises(GuardError):
        run_steps(
            cluster.decoy_send,
            "kube-system",
            DECOY_LABELS,
            api_group=GROUP,
            probes=PROBES,
            steps=["shell-in-pod"],
            exec_send=cluster.exec,
            runner_send=cluster.send,
            pause=lambda _seconds: None,
        )
    assert cluster.calls == []
    assert cluster.execs == []
