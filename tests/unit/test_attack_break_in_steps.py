"""The break-in steps: a program posing as a web server starts a shell, or writes a
runnable file, inside a throwaway pod. Both match ARTEXXETRA's host-level takeover rules
(server-shell, server-wrote-script), which need a process sensor such as Tetragon; Tremor
never installs or relies on one as part of an ordinary run.
"""

from __future__ import annotations

import json
from typing import Any

from tremor.attack_executor import (
    FAKE_SHELL_COMMAND,
    FAKE_SHELL_POD,
    FAKE_SHELL_STEP,
    FAKE_WRITE_COMMAND,
    FAKE_WRITE_PATH,
    FAKE_WRITE_POD,
    FAKE_WRITE_STEP,
    STEP_CATALOGUE,
    break_in_step_objects,
    fake_shell_pod,
    fake_write_pod,
    run_steps,
)
from tremor.attack_guard import Probe

GROUP = "tremor.example.github.io"
DECOY_LABELS = {f"{GROUP}/attack-range": "decoys"}
DECOY_PROBES = [Probe("the internet", "1.1.1.1", 443, "unreachable")]
CONTROL_PROBES = [Probe("the internet", "1.1.1.1", 443, "reachable")]
POD_PATH = "/api/v1/namespaces/range/pods"


class FakeCluster:
    """As in the shell-in-pod tests: the runner creates/waits/deletes, the decoy only execs."""

    def __init__(self, *, create: int = 201, delete: int = 200, exec_status: int = 200) -> None:
        self.create = create
        self.delete = delete
        self.exec_status = exec_status
        self.calls: list[tuple[str, str]] = []
        self.execs: list[tuple[str, str, list[str]]] = []

    def send(self, method: str, path: str, _body: dict[str, Any] | None) -> tuple[int, str]:
        self.calls.append((method, path))
        if method == "POST" and path == POD_PATH:
            return self.create, ""
        if method == "GET" and path.startswith(POD_PATH) and path.count("/") == 5:
            return 200, json.dumps({"status": {"phase": "Running"}})
        if method == "DELETE":
            return self.delete, ""
        return 404, ""

    def decoy_send(self, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        raise AssertionError(f"the decoy must not send its own requests: {method} {path} {body}")

    def exec(self, namespace: str, pod: str, command: list[str]) -> tuple[int, str]:
        self.execs.append((namespace, pod, command))
        return self.exec_status, ""


def _run(step: str, cluster: FakeCluster) -> Any:
    return run_steps(
        cluster.decoy_send,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=DECOY_PROBES,
        control=CONTROL_PROBES,
        steps=[step],
        exec_send=cluster.exec,
        runner_send=cluster.send,
        pause=lambda _seconds: None,
    )


def test_both_steps_are_fixed_throwaway_writes() -> None:
    for name in (FAKE_SHELL_STEP, FAKE_WRITE_STEP):
        spec = STEP_CATALOGUE[name]
        assert spec.supported
        assert spec.throwaway


def test_the_pods_are_harmless_and_have_no_rights_or_host_access() -> None:
    for pod in (fake_shell_pod("range"), fake_write_pod("range")):
        spec = pod["spec"]
        assert spec["automountServiceAccountToken"] is False
        assert "hostPID" not in spec
        assert "hostNetwork" not in spec
        (container,) = spec["containers"]
        assert container["securityContext"]["privileged"] is False
        assert container["securityContext"]["allowPrivilegeEscalation"] is False
        assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}


def test_the_fake_shell_command_copies_busybox_to_a_web_server_name() -> None:
    # The copy's own name is what a web-server-matching rule keys on; "id" is the one
    # fixed, harmless command, never anything from the experiment file.
    joined = " ".join(FAKE_SHELL_COMMAND)
    assert "nginx" in joined
    assert joined.endswith("sh -c id") or "sh -c id" in joined


def test_the_fake_write_command_writes_one_fixed_runnable_file() -> None:
    assert FAKE_WRITE_PATH.endswith(".php")
    assert "nginx" in FAKE_WRITE_PATH or "nginx" in " ".join(FAKE_WRITE_COMMAND)
    joined = " ".join(FAKE_WRITE_COMMAND)
    assert FAKE_WRITE_PATH in joined
    # Only ever the one fixed line is written, never anything read from elsewhere.
    assert "cat " not in joined
    assert "curl" not in joined
    assert "wget" not in joined


def test_the_runner_creates_and_deletes_each_pod_and_the_decoy_sends_nothing() -> None:
    for step, pod_name, command in (
        (FAKE_SHELL_STEP, FAKE_SHELL_POD, FAKE_SHELL_COMMAND),
        (FAKE_WRITE_STEP, FAKE_WRITE_POD, FAKE_WRITE_COMMAND),
    ):
        cluster = FakeCluster()
        result = _run(step, cluster)
        assert ("POST", POD_PATH) in cluster.calls
        assert ("DELETE", f"{POD_PATH}/{pod_name}") in cluster.calls
        assert cluster.execs == [("range", pod_name, command)]
        (step_result,) = result.steps
        assert (step_result.step, step_result.outcome) == (step, "allowed")


def test_a_refused_create_runs_nothing() -> None:
    cluster = FakeCluster(create=403)
    result = _run(FAKE_SHELL_STEP, cluster)
    assert cluster.execs == []
    (step,) = result.steps
    assert (step.status, step.outcome) == (403, "refused")


def test_without_an_exec_transport_both_steps_are_skipped() -> None:
    cluster = FakeCluster()
    result = run_steps(
        cluster.decoy_send,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=DECOY_PROBES,
        control=CONTROL_PROBES,
        steps=[FAKE_SHELL_STEP, FAKE_WRITE_STEP],
        exec_send=None,
        runner_send=cluster.send,
        pause=lambda _seconds: None,
    )
    assert sorted(result.skipped) == sorted([FAKE_SHELL_STEP, FAKE_WRITE_STEP])
    assert cluster.calls == []


def test_the_break_in_role_lets_the_decoy_exec_into_only_these_two_pods() -> None:
    role, binding = break_in_step_objects("range")
    (rule,) = role["rules"]
    assert rule["resources"] == ["pods/exec"]
    assert set(rule["resourceNames"]) == {FAKE_SHELL_POD, FAKE_WRITE_POD}
    assert rule["verbs"] == ["create"]
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "tremor-decoy", "namespace": "range"}
    ]


def test_the_break_in_objects_reach_the_setup_plan_only_when_passed_as_extra() -> None:
    from tremor.attack_setup import setup_plan

    plain = setup_plan("range", api_group=GROUP)
    with_break_in = setup_plan("range", api_group=GROUP, extra=break_in_step_objects("range"))
    assert not any(o.get("metadata", {}).get("name") == "tremor-decoy-break-in" for o in plain)
    assert any(
        o.get("metadata", {}).get("name") == "tremor-decoy-break-in" for o in with_break_in
    )
