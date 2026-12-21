"""End-to-end runs through Chaos Mesh on a real kind cluster.

Opt-in: set TREMOR_CHAOS_MESH=1 after `make kind-up chaos-mesh-up demo-up`
(`make e2e-chaos-mesh` does all three). Never point this at a cluster you do
not own.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from kubernetes import client, config

from tremor import cli
from tremor.resources import to_flat

from . import ledger_helpers as lh

pytestmark = [
    pytest.mark.chaos_mesh,
    pytest.mark.skipif(
        os.environ.get("TREMOR_CHAOS_MESH") != "1", reason="TREMOR_CHAOS_MESH=1 not set"
    ),
]

EXAMPLE = Path(__file__).parents[2] / "examples" / "kind" / "demo-pod-delete.tremor.yaml"
CONTEXT = "kind-tremor"


def _run(tmp_path: Path, *extra: str) -> tuple[int, dict[str, Any]]:
    code = cli.main(
        [
            "run",
            str(EXAMPLE),
            "--engine",
            "chaos-mesh",
            "--context",
            CONTEXT,
            "--report-dir",
            str(tmp_path),
            "--yes",
            *extra,
        ]
    )
    (report,) = tmp_path.rglob("report.json")
    return code, json.loads(report.read_text(encoding="utf-8"))


def _podchaos_left() -> list[str]:
    config.load_kube_config(context=CONTEXT)  # type: ignore[no-untyped-call]
    listing: Any = client.CustomObjectsApi().list_namespaced_custom_object(
        "chaos-mesh.org", "v1alpha1", "tremor-demo", "podchaos"
    )
    return [item["metadata"]["name"] for item in listing["items"]]


def test_pod_kill_through_chaos_mesh_holds_and_cleans_up(tmp_path: Path) -> None:
    code, data = _run(tmp_path)

    assert data["status"] == "completed", data.get("abortReason") or data.get("error")
    assert data["verdict"] == "held"
    assert code == 0
    assert data["engine"] == "chaos-mesh"
    assert data["injection"]["engine"] == "chaos-mesh"
    assert len(data["injection"]["targets"]) == 1
    assert data["restore"]["ok"] is True
    assert _podchaos_left() == []


def test_dry_run_through_chaos_mesh_creates_nothing(tmp_path: Path) -> None:
    code, data = _run(tmp_path, "--dry-run")

    assert code == 0
    assert data["dryRun"] is True
    assert data["injection"]["dryRun"] is True
    assert _podchaos_left() == []


def test_recover_deletes_podchaos_after_sigkill(tmp_path: Path) -> None:
    """Kill Tremor outright once the PodChaos exists. recover deletes it."""
    lh.assert_clean(CONTEXT)
    data = to_flat(yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")))
    data["duration"] = "120s"
    exp = tmp_path / "long.tremor.yaml"
    exp.write_text(yaml.safe_dump(data), encoding="utf-8")

    lh.kill_mid_fault(exp, CONTEXT, tmp_path / "reports", _podchaos_left, "--engine", "chaos-mesh")
    (left,) = _podchaos_left()
    (open_entry,) = lh.entries(CONTEXT)
    (action,) = open_entry.entry.actions
    assert action.kind == "delete-chaos-object"
    assert action.params["name"] == left

    result = lh.recover(CONTEXT)
    (report,) = result["results"]
    assert report["decision"] == "recovered"
    assert report["outcomes"][0]["result"] == "undone"
    lh.wait(lambda: _podchaos_left() == [], 60, "the PodChaos to go")

    again = lh.recover(CONTEXT)
    assert again["results"] == []
    lh.assert_clean(CONTEXT)
