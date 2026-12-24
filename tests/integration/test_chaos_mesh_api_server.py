"""Cutting pods off from the API server on a real kind cluster, and undoing it.

kind stands in for a managed platform here: the pods, the ``kubernetes`` Service and Chaos
Mesh work the same way. What it cannot show is another CNI, or an API server behind a cloud
provider's own network. Same opt-in as test_chaos_mesh.py: ``make e2e-chaos-mesh``.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.resources import to_flat

from . import ledger_helpers as lh
from .chaos_mesh_helpers import (
    CONTEXT,
    DEMO,
    NS,
    chaos_objects,
    injected,
    kubectl,
    run_and_measure,
    seconds,
)

pytestmark = [
    pytest.mark.chaos_mesh,
    pytest.mark.skipif(
        os.environ.get("TREMOR_CHAOS_MESH") != "1", reason="TREMOR_CHAOS_MESH=1 not set"
    ),
]

EXAMPLE = Path(__file__).parents[2] / "examples" / "kind" / "network" / "api-server.tremor.yaml"

#: Like many controllers, it exits when it loses the API server and leaves the rest to the
#: kubelet.
CONTROLLER = """
apiVersion: apps/v1
kind: Deployment
metadata: {name: controller, namespace: tremor-demo}
spec:
  replicas: 1
  selector: {matchLabels: {app: controller}}
  template:
    metadata: {labels: {app: controller}}
    spec:
      terminationGracePeriodSeconds: 1
      containers:
        - name: controller
          image: nginx:1.29-alpine
          command:
            - sh
            - -c
            - >-
              while curl -skf -m 2 -o /dev/null
              "https://$KUBERNETES_SERVICE_HOST:$KUBERNETES_SERVICE_PORT/livez";
              do sleep 1; done; exit 1
"""

#: Matches no namespace, so it never gets a call. Tremor goes by what it says it covers.
WEBHOOK = """
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingWebhookConfiguration
metadata: {name: tremor-e2e-policy}
webhooks:
  - name: policy.tremor-e2e.example
    failurePolicy: Fail
    sideEffects: None
    admissionReviewVersions: [v1]
    namespaceSelector: {matchLabels: {tremor-e2e: nothing-has-this}}
    clientConfig: {service: {name: demo, namespace: tremor-demo}}
    rules:
      - apiGroups: ["*"]
        apiVersions: ["*"]
        operations: ["*"]
        resources: ["*"]
        scope: Namespaced  # the selector does not spare cluster-scoped objects
"""


def _get(jsonpath: str, *what: str) -> str:
    return kubectl("get", *what, "-o", f"jsonpath={jsonpath}").stdout


def _real_address() -> str:
    """Where the API server is, past the Service. Cilium can have pods call it directly."""
    slices = ("endpointslices", "-n", "default", "-l", "kubernetes.io/service-name=kubernetes")
    host = _get("{.items[0].endpoints[0].addresses[0]}", *slices)
    return f"{host}:{_get('{.items[0].ports[0].port}', *slices)}"


def _api_answers(address: str) -> tuple[bool, float]:
    """Whether the API server answers a demo pod at this address, and in how long."""
    call = ["curl", "-skf", "-m", "8", "-o", "/dev/null", "-w", "%{time_total}"]
    out = kubectl("exec", "deploy/demo", "--", *call, f"https://{address}/livez", check=False)
    return out.returncode == 0, float(out.stdout or 0)


def _write(path: Path, **changes: Any) -> Path:
    data = to_flat(yaml.safe_load(EXAMPLE.read_text("utf-8")))
    path.write_text(yaml.safe_dump({**data, **changes}), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    lh.assert_clean(CONTEXT)
    # An earlier test may have left a pod that is still being replaced.
    kubectl("rollout", "status", "deploy/demo", "--timeout=50s")
    lh.wait(lambda: seconds(DEMO) < 0.2, 60, "the demo app to be quick")
    yield
    assert chaos_objects("NetworkChaos") == []


def test_pods_lose_the_api_server_at_every_address_and_nothing_else(tmp_path: Path) -> None:
    service, real = "kubernetes.default.svc", _real_address()
    assert _api_answers(service)[0]
    assert _api_answers(real)[0]
    data, (via_service, direct, demo) = run_and_measure(
        EXAMPLE,
        tmp_path,
        "NetworkChaos",
        lambda: (_api_answers(service), _api_answers(real), seconds(DEMO)),
    )
    assert not via_service[0], "a pod still reached the API server through its Service"
    assert not direct[0], "a pod still reached the API server directly"
    assert demo < 0.5
    assert real in data["injection"]["details"]["apiServer"]
    # The kubelet still reaches the pods, so they stay ready throughout.
    assert len(data["before"]["ready"]) == 3
    assert _api_answers(service)[0]
    assert _api_answers(real)[0]


def test_a_slow_api_server(tmp_path: Path) -> None:
    fault = {"type": "network-latency", "latency": "1s", "peer": {"apiServer": True}}
    experiment = _write(tmp_path / "slow.tremor.yaml", fault=fault, duration="25s")
    _, (api, demo) = run_and_measure(
        experiment,
        tmp_path / "reports",
        "NetworkChaos",
        lambda: (_api_answers(_real_address()), seconds(DEMO)),
    )
    assert api[0]
    assert api[1] > 1.9, api
    assert demo < 0.5, "traffic that is not for the API server was slowed"


def test_a_controller_that_crash_loops_is_restored(tmp_path: Path) -> None:
    """The fault has to come off while the container is down, waiting to be restarted."""
    manifest = tmp_path / "controller.yaml"
    manifest.write_text(CONTROLLER, encoding="utf-8")
    kubectl("apply", "-f", str(manifest))
    try:
        kubectl("rollout", "status", "deploy/controller", "--timeout=60s")
        experiment = _write(
            tmp_path / "controller.tremor.yaml",
            blastRadius={"namespace": NS, "labelSelector": "app=controller", "maxPods": 1},
            duration="45s",
            restore={"timeoutSeconds": 180},
        )
        restarts = ("pods", "-l", "app=controller")
        count = "{.items[0].status.containerStatuses[0].restartCount}"

        def crashed() -> int:
            lh.wait(lambda: int(_get(count, *restarts)) >= 1, 40, "the controller to crash")
            return int(_get(count, *restarts))

        pod = _get("{.items[0].metadata.name}", *restarts)
        run_and_measure(experiment, tmp_path / "reports", "NetworkChaos", crashed)
        assert _get("{.items[0].metadata.name}", *restarts) == pod, "the pod was replaced"

        def stays_up() -> bool:
            before = _get(count, *restarts)
            time.sleep(6)  # it gives up after two seconds without an answer
            ready = _get("{.items[0].status.containerStatuses[0].ready}", *restarts)
            return ready == "true" and _get(count, *restarts) == before

        lh.wait(stays_up, 90, "the controller to stay up")
    finally:
        kubectl("delete", "-f", str(manifest), "--wait=true")


def test_recover_after_sigkill(tmp_path: Path) -> None:
    experiment = _write(tmp_path / "long.tremor.yaml", duration="300s")
    on = partial(injected, "NetworkChaos")
    lh.kill_mid_fault(experiment, CONTEXT, tmp_path / "r", on, "--engine", "chaos-mesh")
    assert not _api_answers("kubernetes.default.svc")[0]
    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered"
    lh.wait(lambda: chaos_objects("NetworkChaos") == [], 60, "the NetworkChaos to go")
    assert _api_answers("kubernetes.default.svc")[0]
    lh.assert_clean(CONTEXT)


def test_pods_behind_a_webhook_the_clean_up_needs_are_refused(tmp_path: Path) -> None:
    manifest = tmp_path / "webhook.yaml"
    manifest.write_text(WEBHOOK, encoding="utf-8")
    kubectl("apply", "-f", str(manifest))
    try:
        argv = ["run", str(EXAMPLE), "--engine", "chaos-mesh", "--context", CONTEXT, "--dry-run"]
        code = cli.main([*argv, "--report-dir", str(tmp_path / "reports")])
    finally:
        kubectl("delete", "-f", str(manifest))
    assert code != 0
    (path,) = (tmp_path / "reports").rglob("report.json")
    assert "policy.tremor-e2e.example" in json.loads(path.read_text("utf-8"))["error"]
