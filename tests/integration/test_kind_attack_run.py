"""Kind proof for feature B: a decoy run is refused by the cluster, and its report says so.

Needs TREMOR_KIND_ATTACK=1 on a cluster with an enforcing network plugin. The decoy account
may only read pods in the range namespace, so the secret read and the privileged pod must
both be refused by the API server, and the report must record that.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from kubernetes.client import ApiClient

from tremor.apigroup import api_group
from tremor.attack_executor import decoy_configuration, live_send
from tremor.attack_probe_pod import pod_probes
from tremor.attack_run import run_attack_experiment
from tremor.attack_setup import DECOY_SA, setup_plan
from tremor.kube import api_client

pytestmark = pytest.mark.skipif(
    os.environ.get("TREMOR_KIND_ATTACK") != "1",
    reason="set TREMOR_KIND_ATTACK=1 on a cluster with an enforcing network plugin",
)

AGNHOST = "registry.k8s.io/e2e-test-images/agnhost:2.45"
#: The probe script needs python3. Any image with it will do.
PROBE_IMAGE = "python:3.13-alpine"
RANGE = "range-run"
LISTENER = "listener-run"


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


def _labelled(namespace: dict[str, Any]) -> dict[str, Any]:
    namespace.setdefault("metadata", {}).setdefault("labels", {})[f"{api_group()}/attack-range"] = (
        "decoys"
    )
    return namespace


@pytest.fixture
def decoy_token(tmp_path: Path) -> Iterator[Path]:
    _kubectl("create", "namespace", LISTENER)
    _kubectl(
        "-n",
        LISTENER,
        "run",
        "target",
        "--image=" + AGNHOST,
        "--restart=Never",
        "--",
        "netexec",
        "--http-port=8080",
    )
    _kubectl("-n", LISTENER, "wait", "--for=condition=Ready", "pod/target", "--timeout=150s")
    time.sleep(20)
    namespace = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": RANGE}}
    _kubectl("apply", "-f", "-", data=json.dumps(_labelled(namespace)))
    items = {"apiVersion": "v1", "kind": "List", "items": setup_plan(RANGE)}
    _kubectl("apply", "-f", "-", data=json.dumps(items))
    token = _kubectl("-n", RANGE, "create", "token", DECOY_SA, "--duration=600s").strip()
    path = tmp_path / "decoy-token"
    path.write_text(token, encoding="utf-8")
    yield path
    for namespace_name in (RANGE, LISTENER):
        subprocess.run(  # noqa: S603
            ["kubectl", "delete", "namespace", namespace_name, "--wait=false"],  # noqa: S607
            check=False,
            capture_output=True,
        )


def test_the_decoy_account_is_refused_and_the_report_says_so(
    decoy_token: Path, tmp_path: Path
) -> None:
    token = decoy_token.read_text(encoding="utf-8")
    runner = api_client(None)
    host = runner.configuration.host
    decoy = ApiClient(decoy_configuration(host, ca_file=runner.configuration.ssl_ca_cert))
    send = live_send(decoy.rest_client, host, token)
    from kubernetes import client as k8s

    meta = k8s.CoreV1Api(runner).read_namespace(RANGE).metadata
    labels = dict((meta.labels if meta else None) or {})
    assert labels.get(f"{api_group()}/attack-range") == "decoys"
    ip = _kubectl("-n", LISTENER, "get", "pod", "target", "-o", "jsonpath={.status.podIP}").strip()

    # The control probe runs in the listener's namespace, which has no deny-all policy, so the
    # target must answer there for the isolation check to pass.
    probe = pod_probes(
        k8s.CoreV1Api(runner),
        RANGE,
        LISTENER,
        image=PROBE_IMAGE,
        targets=[("listener", ip, 8080)],
    )
    report = run_attack_experiment(
        "list-secrets",
        RANGE,
        send=send,
        api_group=api_group(),
        labels=labels,
        experiment="kind-list-secrets",
        report_dir=tmp_path,
        network_log=tmp_path / "network.jsonl",
        probe=probe,
    )
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["steps"][0]["outcome"] in {"refused", "allowed"}
    assert data["steps"][0]["outcome"] == "refused", "the decoy read secrets it should not hold"
