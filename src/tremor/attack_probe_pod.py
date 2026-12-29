"""Runs the isolation probes as pods, so each one tries the network from where it counts.

The decoy probe runs inside the decoy namespace, under its deny-all egress policy. The
control probe runs in a control namespace with no policy, and must reach every target,
which shows the target is alive. Each pod has no API token and no privileges, runs the
fixed script below, prints one JSON line per target, and is deleted afterwards.
"""

from __future__ import annotations

import contextlib
import json
import time
import uuid
from collections.abc import Callable
from typing import Any

from kubernetes.client.exceptions import ApiException

from tremor.attack_guard import GuardError, Probe, parse_probe_output
from tremor.attack_setup import PROBE_SA, probe_pod

#: The probe script. It reads ``[[name, host, port], ...]`` from its one argument.
PROBE_SCRIPT = """\
import json, socket, sys
for name, host, port in json.loads(sys.argv[1]):
    try:
        socket.getaddrinfo(host, port)
    except OSError:
        print(json.dumps({"name": name, "status": "unresolved"}), flush=True)
        continue
    try:
        with socket.create_connection((host, port), timeout=3):
            status = "reachable"
    except OSError:
        status = "unreachable"
    print(json.dumps({"name": name, "status": status}), flush=True)
"""

#: Returns ``(decoy probes, control probes)``.
ProbeFn = Callable[[], tuple[list[Probe], list[Probe]]]


def probe_pod_manifest(
    namespace: str,
    name: str,
    image: str,
    targets: list[tuple[str, str, int]],
    *,
    service_account: str = PROBE_SA,
) -> dict[str, Any]:
    """The probe pod for ``namespace``, running :data:`PROBE_SCRIPT` against ``targets``."""
    command = ["python3", "-c", PROBE_SCRIPT, json.dumps([list(t) for t in targets])]
    return probe_pod(
        namespace,
        name=name,
        image=image,
        command=command,
        service_account=service_account,
    )


def _wait_for_end(core: Any, name: str, namespace: str, timeout: float) -> str:
    deadline = time.monotonic() + timeout
    while True:
        phase = str(core.read_namespaced_pod(name, namespace).status.phase or "")
        if phase in ("Succeeded", "Failed"):
            return phase
        if time.monotonic() > deadline:
            raise GuardError(f"probe pod {name} did not finish, so isolation is not shown")
        time.sleep(2)


def run_probe_pod(
    core: Any,
    namespace: str,
    *,
    image: str,
    targets: list[tuple[str, str, int]],
    role: str,
    service_account: str = PROBE_SA,
    timeout: float = 120.0,
) -> list[Probe]:
    """Run one probe pod to the end and return its results. The pod is always deleted."""
    name = f"tremor-probe-{role}-{uuid.uuid4().hex[:8]}"
    pod = probe_pod_manifest(namespace, name, image, targets, service_account=service_account)
    core.create_namespaced_pod(namespace, pod)
    try:
        phase = _wait_for_end(core, name, namespace, timeout)
        if phase != "Succeeded":
            raise GuardError(f"{role} probe pod ended {phase}, so isolation is not shown")
        text = core.read_namespaced_pod_log(name, namespace)
    finally:
        with contextlib.suppress(ApiException):  # Best effort: a leftover pod has no rights.
            core.delete_namespaced_pod(name, namespace)
    return parse_probe_output(text, targets)


def pod_probes(
    core: Any,
    decoy_namespace: str,
    control_namespace: str,
    *,
    image: str,
    targets: list[tuple[str, str, int]],
) -> ProbeFn:
    """A :data:`ProbeFn` that runs the decoy probe, then the control probe."""

    def probe() -> tuple[list[Probe], list[Probe]]:
        decoy = run_probe_pod(core, decoy_namespace, image=image, targets=targets, role="decoy")
        control = run_probe_pod(
            core,
            control_namespace,
            image=image,
            targets=targets,
            role="control",
            service_account="default",
        )
        return decoy, control

    return probe
