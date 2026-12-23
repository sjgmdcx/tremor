"""The files ``tremor init`` writes, run as written on a real kind cluster.

Only the fault window is shortened. Opt-in like test_kind.py (TREMOR_KIND=1) and
test_chaos_mesh.py (TREMOR_CHAOS_MESH=1).
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tremor import cli

from . import ledger_helpers as lh
from .chaos_mesh_helpers import CONTEXT, DEMO, NS, kubectl

MANIFEST = Path(__file__).parent / "stateful-app.yaml"


def native(test: Any) -> Any:
    skip = pytest.mark.skipif(os.environ.get("TREMOR_KIND") != "1", reason="TREMOR_KIND=1 not set")
    return pytest.mark.kind(skip(test))


def chaos_mesh(test: Any) -> Any:
    skip = pytest.mark.skipif(
        os.environ.get("TREMOR_CHAOS_MESH") != "1", reason="TREMOR_CHAOS_MESH=1 not set"
    )
    return pytest.mark.chaos_mesh(skip(test))


def _available(workload: str) -> bool:
    status = json.loads(kubectl("get", workload, "-o", "json").stdout)["status"]
    return (status.get("availableReplicas"), status.get("updatedReplicas")) == (3, 3)


@pytest.fixture
def demo() -> str:
    lh.assert_clean(CONTEXT)
    lh.wait(lambda: _available("deploy/demo"), 120, "the demo Deployment to be available")
    return "demo"


@pytest.fixture
def ledger() -> Iterator[str]:
    lh.assert_clean(CONTEXT)
    kubectl("apply", "-f", str(MANIFEST))
    try:
        lh.wait(lambda: _available("sts/ledger"), 180, "the StatefulSet to be available")
        yield "ledger"
    finally:
        kubectl("delete", "-f", str(MANIFEST), "--wait=false")


def _run_all(tmp_path: Path, kind: str, name: str, engine: str, *extra: str) -> dict[str, Any]:
    """Generate the starters and run each. Returns the reports by experiment file name."""
    folder = tmp_path / "experiments"
    argv = ["init", kind, name, "--namespace", NS, "--replicas", "3", "--engine", engine]
    assert cli.main([*argv, "--dir", str(folder), *extra]) == 0
    reports = {}
    for path in sorted(folder.rglob("*.yaml")):
        text = path.read_text(encoding="utf-8")
        assert text.count("duration: 1m\n") == 1
        path.write_text(text.replace("duration: 1m\n", "duration: 20s\n"), encoding="utf-8")
        out = tmp_path / "reports" / path.stem
        run = ["run", str(path), "--engine", engine, "--context", CONTEXT, "--yes"]
        code = cli.main([*run, "--report-dir", str(out)])
        (report,) = out.rglob("report.json")
        data = json.loads(report.read_text(encoding="utf-8"))
        assert (data["verdict"], code) == ("held", 0), data
        reports[path.stem] = data
    assert lh.entries(CONTEXT) == []
    return reports


@native
def test_web_starters_hold_on_the_demo(tmp_path: Path, demo: str) -> None:
    reports = _run_all(tmp_path, "web", demo, "kubernetes", "--url", DEMO)
    assert set(reports) == {"loses-a-pod", "restarts"}


@native
def test_stateful_starters_replace_the_pods(tmp_path: Path, ledger: str) -> None:
    def uids() -> dict[str, str]:
        items = json.loads(kubectl("get", "pods", "-l", "app=ledger", "-o", "json").stdout)["items"]
        return {p["metadata"]["name"]: p["metadata"]["uid"] for p in items}

    before = uids()
    reports = _run_all(tmp_path, "stateful", ledger, "kubernetes")
    assert set(reports) == {"loses-a-pod", "restarts"}
    after = uids()
    assert set(after) == set(before) == {"ledger-0", "ledger-1", "ledger-2"}
    assert not set(after.values()) & set(before.values())


@chaos_mesh
def test_chaos_mesh_web_starters_hold_on_the_demo(tmp_path: Path, demo: str) -> None:
    reports = _run_all(tmp_path, "web", demo, "chaos-mesh", "--url", DEMO)
    assert set(reports) == {"loses-a-pod", "has-a-slow-pod", "has-a-busy-cpu"}


@chaos_mesh
def test_chaos_mesh_stateful_starters_hold(tmp_path: Path, ledger: str) -> None:
    reports = _run_all(tmp_path, "stateful", ledger, "chaos-mesh")
    assert set(reports) == {"loses-a-pod", "has-a-pod-cut-off", "has-a-busy-cpu"}
