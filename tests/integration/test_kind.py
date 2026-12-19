"""End-to-end run against a real kind cluster.

Opt-in: set TREMOR_KIND=1 after `make kind-up` (see README). Never point this
at a cluster you do not own.
"""

from __future__ import annotations

import os
import json
from pathlib import Path

import pytest

from tremor import cli

pytestmark = [
    pytest.mark.kind,
    pytest.mark.skipif(os.environ.get("TREMOR_KIND") != "1", reason="TREMOR_KIND=1 not set"),
]

EXAMPLE = Path(__file__).parents[2] / "examples" / "kind" / "demo-pod-delete.tremor.yaml"


def test_pod_delete_experiment_runs_and_writes_report(tmp_path: Path) -> None:
    code = cli.main(
        ["run", str(EXAMPLE), "--context", "kind-tremor", "--report-dir", str(tmp_path), "--yes"]
    )

    assert code == 0
    (report,) = tmp_path.rglob("report.json")
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["status"] == "completed"
    assert len(data["injection"]["targets"]) == 1
    assert len(data["after"]["ready"]) == len(data["before"]["ready"])
