"""The Helm chart installed on kind: what its accounts may do, and one real run.

Opt-in: set TREMOR_KIND_HELM=1 after `make helm-up` (see deploy/helm/tremor/README.md),
which installs the chart with tests/integration/helm/values-kind.yaml into a
namespace enforcing Pod Security "restricted". Never point this at a cluster you do
not own: the run deletes a demo pod.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.resources import APPROVAL_PLURAL, api_group, api_version

pytestmark = [
    pytest.mark.kind_helm,
    pytest.mark.skipif(
        os.environ.get("TREMOR_KIND_HELM") != "1", reason="TREMOR_KIND_HELM=1 not set"
    ),
]

HERE = Path(__file__).parent / "helm"


@pytest.fixture(autouse=True)
def _default_api_group() -> None:
    """Keep the environment make e2e-helm set (TREMOR_OWNER), which tests/conftest.py clears."""


CONTEXT = os.environ.get("TREMOR_KIND_CONTEXT", "kind-tremor")
NS = "tremor-system"
RUNNER = f"system:serviceaccount:{NS}:tremor-runner"
JOB = f"system:serviceaccount:{NS}:tremor-job"


def kubectl(*args: str, stdin: str | None = None, check: bool = True) -> str:
    result = subprocess.run(  # noqa: S603
        ["kubectl", "--context", CONTEXT, *args],  # noqa: S607
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"kubectl {' '.join(args)} failed: {result.stderr}")
    return result.stdout + result.stderr


def can_i(who: str, verb: str, resource: str, namespace: str | None = None) -> bool:
    ns = ["--namespace", namespace] if namespace else []
    out = kubectl("auth", "can-i", verb, resource, f"--as={who}", *ns, check=False)
    return out.strip().splitlines()[0] == "yes"


def test_runner_is_available_under_pod_security_restricted() -> None:
    labels = json.loads(kubectl("get", "namespace", NS, "-o", "json"))["metadata"]["labels"]
    assert labels["pod-security.kubernetes.io/enforce"] == "restricted"
    kubectl("-n", NS, "rollout", "status", "deploy/tremor-runner", "--timeout=180s")


def test_crds_are_in_the_group_the_values_chose() -> None:
    """values-kind.yaml sets an owner, so the group is not upstream's."""
    from tremor.apigroup import DEFAULT_API_GROUP

    assert api_group() != DEFAULT_API_GROUP, "run with TREMOR_OWNER=tremor-ci (make e2e-helm)"
    kubectl("get", "crd", f"experiments.{api_group()}")


@pytest.mark.parametrize(
    ("who", "verb", "resource", "namespace", "allowed"),
    [
        # The Job account may delete pods only where the values bound pod-delete.
        (JOB, "delete", "pods", "tremor-demo", True),
        (JOB, "delete", "pods", "default", False),
        (JOB, "delete", "pods", "kube-system", False),
        (JOB, "delete", "pods", NS, False),
        (JOB, "patch", "nodes", None, False),
        (JOB, "get", "secrets", NS, False),
        (JOB, "create", "pods", "tremor-demo", False),
        (JOB, "patch", f"experiments.{api_group()}", NS, False),
        # The runner schedules and reads; it never injects and reads no Secrets.
        (RUNNER, "create", "jobs.batch", NS, True),
        (RUNNER, "create", "jobs.batch", "tremor-demo", False),
        (RUNNER, "list", f"experiments.{api_group()}", NS, True),
        (RUNNER, "delete", "pods", "tremor-demo", False),
        (RUNNER, "delete", "pods", NS, False),
        (RUNNER, "create", "pods", NS, False),
        (RUNNER, "get", "secrets", NS, False),
        (RUNNER, "patch", "nodes", None, False),
        (RUNNER, "list", "pods", "default", False),
    ],
)
def test_accounts_have_only_what_the_chart_grants(
    who: str, verb: str, resource: str, namespace: str | None, allowed: bool
) -> None:
    assert can_i(who, verb, resource, namespace) is allowed


def test_tremor_accounts_cannot_change_the_tool_config() -> None:
    for who in (RUNNER, JOB):
        out = kubectl(
            "-n",
            NS,
            "label",
            "configmap",
            "tremor-config",
            "tampered=yes",
            f"--as={who}",
            "--dry-run=server",
            check=False,
        )
        assert "config-guard" in out or "may not change the tool config" in out, out
        # A ledger ConfigMap is still allowed.
        cm = yaml.safe_dump(
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": "tremor-guard-check", "namespace": NS},
            }
        )
        kubectl("create", "-f", "-", f"--as={who}", "--dry-run=server", stdin=cm)


def _approval_status(name: str) -> dict[str, Any]:
    out = kubectl("-n", NS, "get", f"{APPROVAL_PLURAL}.{api_group()}", name, "-o", "json")
    status: dict[str, Any] = json.loads(out).get("status") or {}
    return status


def _read_stored_report(location: str, reader: dict[str, Any]) -> dict[str, Any]:
    """Read ``report.json`` from the volume in a pod of its own, not the Job's."""
    path = location.removeprefix("pvc/tremor-reports/")
    reader["spec"]["containers"][0]["args"].append(f"/reports/{path}/report.json")
    kubectl("-n", NS, "delete", "pod", "reports-reader", "--ignore-not-found")
    kubectl("-n", NS, "apply", "-f", "-", stdin=yaml.safe_dump(reader))
    kubectl(
        "-n",
        NS,
        "wait",
        "pod/reports-reader",
        "--for=jsonpath={.status.phase}=Succeeded",
        "--timeout=120s",
    )
    report: dict[str, Any] = json.loads(kubectl("-n", NS, "logs", "reports-reader"))
    return report


def test_a_basic_run_with_only_the_charts_permissions(tmp_path: Path) -> None:
    """Experiment and approval in, Job out, the demo pod deleted and the run held.

    The full report is still readable from the volume once the Job and its pod are gone.
    """
    claim, reader = yaml.safe_load_all((HERE / "reports.yaml").read_text(encoding="utf-8"))
    kubectl("-n", NS, "apply", "-f", "-", stdin=yaml.safe_dump(claim))

    experiment = yaml.safe_load((HERE / "demo-in-cluster.yaml").read_text(encoding="utf-8"))
    experiment["apiVersion"] = api_version()
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.safe_dump(experiment), encoding="utf-8")
    kubectl("apply", "-f", str(path))

    approval_file = tmp_path / "approval.yaml"
    name = f"demo-in-cluster-ci-{int(time.time())}"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.main(
            [
                "approve",
                str(path),
                "--as-resource",
                "--by",
                "ci",
                "--approval-name",
                name,
                "--namespace",
                NS,
            ]
        )
    assert code == 0
    approval_file.write_text(buf.getvalue(), encoding="utf-8")
    kubectl("apply", "-f", str(approval_file))

    deadline = time.monotonic() + 300
    status: dict[str, Any] = {}
    while time.monotonic() < deadline:
        status = _approval_status(name)
        if status.get("phase") in {"Completed", "Failed", "Refused"}:
            break
        time.sleep(5)
    job = status.get("job")
    logs = kubectl("-n", NS, "logs", f"job/{job}", "--tail=80", check=False) if job else ""
    assert status.get("phase") == "Completed", f"{status}\n{logs}"
    assert status.get("verdict") == "held", f"{status}\n{logs}"
    assert status.get("restoreOk") is True, f"{status}\n{logs}"

    # The fault ran as the Job account, and the ledger entry was closed.
    pod = json.loads(kubectl("-n", NS, "get", "pods", "-l", f"job-name={job}", "-o", "json"))
    (job_pod,) = pod["items"]
    assert job_pod["spec"]["serviceAccountName"] == "tremor-job"

    (stored,) = status["reports"]
    assert stored["delivered"] is True, stored
    kubectl("-n", NS, "delete", "job", str(job), "--cascade=foreground", "--wait")
    report = _read_stored_report(stored["location"], reader)
    assert report["runId"] == status["runId"]
    assert report["verdict"] == "held"
    assert report["approvedBy"] == "ci"
