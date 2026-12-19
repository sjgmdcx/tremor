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
from kubernetes import client, config

from tremor import cli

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

    assert data["status"] == "completed", data.get("abort_reason") or data.get("error")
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
    assert data["dry_run"] is True
    assert data["injection"]["dry_run"] is True
    assert _podchaos_left() == []
