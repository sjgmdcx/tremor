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
