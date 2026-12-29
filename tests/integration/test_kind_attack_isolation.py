"""Kind proof for feature A: the deny-all policy is enforced and stops a decoy probe.

Runs only where TREMOR_KIND_ATTACK=1 is set, on a cluster whose network plugin enforces
NetworkPolicy (see hack/kind-attack.yaml). A control probe from a namespace without the
policy must succeed. Without that control, a blocked probe could mean nothing.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import time
from typing import Any

import pytest

from tremor.attack_setup import PROBE_SA, probe_pod, setup_plan

pytestmark = pytest.mark.skipif(
    os.environ.get("TREMOR_KIND_ATTACK") != "1",
    reason="set TREMOR_KIND_ATTACK=1 on a cluster with an enforcing network plugin",
)

AGNHOST = "registry.k8s.io/e2e-test-images/agnhost:2.45"
RANGE = "range"
CONTROL = "control"
LISTENER = "listener"


def _kubectl(*args: str, data: str | None = None) -> str:
    result = subprocess.run(  # noqa: S603
        ["kubectl", *args],  # noqa: S607
        input=data,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    if result.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _pod_probe(namespace: str, name: str, target: str, *, account: str) -> dict[str, Any]:
    """A probe pod that connects to ``target`` and exits, under the given service account."""
    pod = copy.deepcopy(probe_pod(namespace))
    pod["metadata"]["name"] = name
    pod["spec"]["serviceAccountName"] = account
    container = pod["spec"]["containers"][0]
    container["image"] = AGNHOST
    container["command"] = ["/agnhost", "connect", "--timeout=5s", target]
    container["securityContext"]["runAsUser"] = 65534
    return pod


def _logs(namespace: str, name: str) -> str:
    result = subprocess.run(  # noqa: S603
        ["kubectl", "-n", namespace, "logs", name, "--all-containers=true"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return (result.stdout + result.stderr).strip()[-1500:]


def _events(namespace: str) -> str:
    result = subprocess.run(  # noqa: S603
        ["kubectl", "-n", namespace, "get", "events", "--sort-by=.lastTimestamp"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return result.stdout.strip()[-1500:]


def _wait_for_phase(namespace: str, name: str, phases: set[str]) -> str:
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        phase = _kubectl(
            "-n", namespace, "get", "pod", name, "-o", "jsonpath={.status.phase}"
        ).strip()
        if phase in phases:
            return phase
        time.sleep(3)
    raise AssertionError(f"{namespace}/{name} did not reach {phases}")


@pytest.fixture
def cluster() -> Any:
    for namespace in (RANGE, CONTROL, LISTENER):
        _kubectl("create", "namespace", namespace)
    _kubectl(
        "-n",
        LISTENER,
        "run",
        "target",
        f"--image={AGNHOST}",
        "--restart=Never",
        "--",
        "netexec",
        "--http-port=8080",
    )
    # Wait until the listener answers, not just until its container runs, or the control
    # would be refused for the wrong reason.
    _kubectl("-n", LISTENER, "wait", "--for=condition=Ready", "pod/target", "--timeout=150s")
    # No readiness probe is set, so Ready only means the container started. Let netexec bind.
    time.sleep(20)
    ip = _kubectl("-n", LISTENER, "get", "pod", "target", "-o", "jsonpath={.status.podIP}").strip()
    yield f"{ip}:8080"
    for namespace in (RANGE, CONTROL, LISTENER):
        subprocess.run(  # noqa: S603
            ["kubectl", "delete", "namespace", namespace, "--wait=false"],  # noqa: S607
            check=False,
            capture_output=True,
        )


def test_deny_all_policy_stops_the_decoy_probe_and_the_control_gets_through(cluster: str) -> None:
    # The decoy namespace gets the ordered setup first: the policy, then the identities.
    plan = {"apiVersion": "v1", "kind": "List", "items": setup_plan(RANGE)}
    _kubectl("apply", "-f", "-", data=json.dumps(plan))
    _kubectl(
        "-n",
        RANGE,
        "apply",
        "-f",
        "-",
        data=json.dumps(_pod_probe(RANGE, "probe-range", cluster, account=PROBE_SA)),
    )
    _kubectl(
        "-n",
        CONTROL,
        "apply",
        "-f",
        "-",
        data=json.dumps(_pod_probe(CONTROL, "probe-control", cluster, account="default")),
    )

    control = _wait_for_phase(CONTROL, "probe-control", {"Succeeded", "Failed"})
    blocked = _wait_for_phase(RANGE, "probe-range", {"Succeeded", "Failed"})

    if control != "Succeeded":
        raise AssertionError(
            f"control probe ended {control}, so the test proves nothing. "
            f"logs: {_logs(CONTROL, 'probe-control')} "
            f"listener logs: {_logs(LISTENER, 'target')} "
            f"events: {_events(CONTROL)}"
        )
    assert blocked == "Failed", "the decoy probe reached the listener through the deny-all policy"
