"""End-to-end runs against a real kind cluster.

Opt-in: set TREMOR_KIND=1 after `make kind-up` (see README). The cluster must
be created from examples/kind/cluster.yaml so NodePorts 30080 and 30081 reach
the host. Never point this at a cluster you do not own.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.resources import to_flat

from . import ledger_helpers as lh

pytestmark = [
    pytest.mark.kind,
    pytest.mark.skipif(os.environ.get("TREMOR_KIND") != "1", reason="TREMOR_KIND=1 not set"),
]

EXAMPLES = Path(__file__).parents[2] / "examples" / "kind"


OTHER_CLUSTER = "aaaaaaaa-0000-4000-8000-000000000001"


def _kube_system_uid() -> str:
    from kubernetes import client, config

    api = client.CoreV1Api(
        config.new_client_from_config(context="kind-tremor")  # type: ignore[no-untyped-call]
    )
    metadata = api.read_namespace("kube-system").metadata
    assert metadata is not None
    return str(metadata.uid)


def _run(name: str, tmp_path: Path, *extra: str) -> tuple[int, dict[str, Any]]:
    code = cli.main(
        [
            "run",
            str(EXAMPLES / name),
            "--context",
            "kind-tremor",
            "--report-dir",
            str(tmp_path),
            "--yes",
            *extra,
        ]
    )
    (report,) = tmp_path.rglob("report.json")
    return code, json.loads(report.read_text(encoding="utf-8"))


def test_replicated_app_survives_pod_loss(tmp_path: Path) -> None:
    code, data = _run("demo-pod-delete.tremor.yaml", tmp_path)

    assert data["status"] == "completed", data.get("abortReason") or data.get("error")
    assert data["verdict"] == "held"
    assert code == 0
    assert len(data["injection"]["targets"]) == 1
    assert data["restore"]["ok"] is True
    assert data["clusterUid"] == _kube_system_uid()


def test_kubernetes_probes_read_the_cluster(tmp_path: Path) -> None:
    code, data = _run("demo-kubernetes-probes.tremor.yaml", tmp_path)

    assert data["verdict"] == "held", data["probeResults"]
    assert code == 0
    before = {r["name"]: r["detail"] for r in data["probeResults"] if r["phase"] == "before"}
    assert before == {
        "enough-replicas": "value 3 >= 2 (3 replicas wanted)",
        "budget-recovers": "value 1 >= 1",
        "no-restarts": "value 0 <= 0",
    }


def test_a_probe_of_something_missing_stops_the_run_before_the_fault(tmp_path: Path) -> None:
    data = yaml.safe_load(
        (EXAMPLES / "demo-kubernetes-probes.tremor.yaml").read_text(encoding="utf-8")
    )
    data["spec"]["steadyState"]["probes"][1]["podDisruptionBudget"] = "missing"
    path = tmp_path / "missing.tremor.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")

    code, report = _run(str(path), tmp_path / "reports")

    assert code == 1
    assert report["status"] == "not-steady"
    assert report["injection"] is None
    (failed,) = [r for r in report["probeResults"] if not r["ok"]]
    assert "404" in failed["detail"]


def test_failed_probe_aborts_and_restores(tmp_path: Path) -> None:
    """A failed probe aborts the run and the blast radius is restored."""
    code, data = _run("fragile-pod-delete.tremor.yaml", tmp_path, "--expect", "aborted")

    assert data["status"] == "aborted", data
    assert "fragile-responds" in data["abortReason"]
    assert data["restore"]["ok"] is True
    assert len(data["after"]["ready"]) == len(data["before"]["ready"]) == 1
    assert code == 0


def test_recover_after_sigkill_mid_pod_delete(tmp_path: Path) -> None:
    """Kill Tremor outright during the hold. recover closes the entry: nothing to undo."""
    lh.assert_clean("kind-tremor")
    data = to_flat(
        yaml.safe_load((EXAMPLES / "demo-pod-delete.tremor.yaml").read_text(encoding="utf-8"))
    )
    data["duration"] = "120s"
    exp = tmp_path / "long.tremor.yaml"
    exp.write_text(yaml.safe_dump(data), encoding="utf-8")

    lh.kill_mid_fault(exp, "kind-tremor", tmp_path / "reports", lambda: lh.entries("kind-tremor"))
    (open_entry,) = lh.entries("kind-tremor")
    assert open_entry.entry.fault_type == "pod-delete"

    result = lh.recover("kind-tremor")
    (report,) = result["results"]
    assert report["decision"] == "recovered"
    assert report["outcomes"] == []
    lh.assert_clean("kind-tremor")


@pytest.mark.parametrize("pinned_here", [True, False])
def test_a_pin_follows_the_cluster_not_the_context_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pinned_here: bool,
) -> None:
    """A context renamed to ``staging`` runs only if this cluster is the one pinned."""
    from kubernetes import config

    source = Path(config.KUBE_CONFIG_DEFAULT_LOCATION).expanduser()
    kubeconfig = yaml.safe_load(source.read_text(encoding="utf-8"))
    for entry in kubeconfig["contexts"]:
        if entry["name"] == "kind-tremor":
            entry["name"] = "staging"
    renamed = tmp_path / "kubeconfig"
    renamed.write_text(yaml.safe_dump(kubeconfig), encoding="utf-8")
    renamed.chmod(0o600)
    uid = _kube_system_uid()
    pin = {"name": "staging", "clusterUid": uid if pinned_here else OTHER_CLUSTER}
    tool_config = tmp_path / "config.yaml"
    tool_config.write_text(yaml.safe_dump({"allowedContexts": [pin]}), encoding="utf-8")
    tool_config.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(tool_config))
    # The client library reads $KUBECONFIG once, at import.
    monkeypatch.setattr("kubernetes.config.kube_config.KUBE_CONFIG_DEFAULT_LOCATION", str(renamed))

    code = cli.main(
        [
            "run",
            str(EXAMPLES / "demo-pod-delete.tremor.yaml"),
            "--context",
            "staging",
            "--report-dir",
            str(tmp_path / "reports"),
            "--dry-run",
        ]
    )

    assert code == (0 if pinned_here else 2)
    assert (uid in capsys.readouterr().err) is not pinned_here
