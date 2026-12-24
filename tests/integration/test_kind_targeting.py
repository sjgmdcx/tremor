"""Percent, workloadRef, excludeLabels and PodDisruptionBudgets on a real kind cluster.

Opt-in like test_kind.py (TREMOR_KIND=1) and test_chaos_mesh.py (TREMOR_CHAOS_MESH=1).
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.resources import to_flat

from . import ledger_helpers as lh

EXAMPLE = Path(__file__).parents[2] / "examples" / "kind" / "demo-percent.tremor.yaml"
CONTEXT, NAMESPACE = "kind-tremor", "tremor-demo"


def _opt_in(engine: str, mark: pytest.MarkDecorator, variable: str) -> Any:
    skip = pytest.mark.skipif(os.environ.get(variable) != "1", reason=f"{variable}=1 not set")
    return pytest.param(engine, marks=[mark, skip])


both_engines = pytest.mark.parametrize(
    "engine",
    [
        _opt_in("kubernetes", pytest.mark.kind, "TREMOR_KIND"),
        _opt_in("chaos-mesh", pytest.mark.chaos_mesh, "TREMOR_CHAOS_MESH"),
    ],
)


def _core() -> Any:
    from kubernetes import client, config

    return client.CoreV1Api(
        config.new_client_from_config(context=CONTEXT)  # type: ignore[no-untyped-call]
    )


def _pods() -> dict[str, Any]:
    items = _core().list_namespaced_pod(NAMESPACE, label_selector="app=demo").items
    return {p.metadata.name: p for p in items if p.metadata.deletion_timestamp is None}


def _settled() -> bool:
    ready = [
        any(c.type == "Ready" and c.status == "True" for c in p.status.conditions or [])
        for p in _pods().values()
    ]
    return len(ready) == 3 and all(ready)


@pytest.fixture
def two_kept() -> Iterator[set[str]]:
    """Two of the three demo pods are labelled chaos=never."""
    lh.wait(_settled, 120, "the demo pods to be ready")
    kept = set(sorted(_pods())[:2])
    core = _core()
    for name in kept:
        core.patch_namespaced_pod(name, NAMESPACE, {"metadata": {"labels": {"chaos": "never"}}})
    yield kept
    for name in kept & set(_pods()):
        core.patch_namespaced_pod(name, NAMESPACE, {"metadata": {"labels": {"chaos": None}}})


def _run(engine: str, tmp_path: Path, **radius: Any) -> tuple[int, dict[str, Any]]:
    data = to_flat(yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")))
    data["blastRadius"].update(radius)
    tmp_path.mkdir(exist_ok=True)
    path = tmp_path / "exp.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    out = tmp_path / "reports"
    args = ["--engine", engine, "--context", CONTEXT, "--report-dir", str(out), "--yes"]
    code = cli.main(["run", str(path), *args])
    (report,) = out.rglob("report.json")
    return code, json.loads(report.read_text(encoding="utf-8"))


@both_engines
def test_a_share_of_a_workload(engine: str, tmp_path: Path) -> None:
    lh.wait(_settled, 120, "the demo pods to be ready")
    code, data = _run(engine, tmp_path)
    assert data["verdict"] == "held", data
    assert code == 0
    details = data["injection"]["details"]
    assert (details["eligible"], details["percent"]) == (3, 34)
    assert details["disruptionsAllowed"] == {"demo": 1}
    assert len(data["injection"]["targets"]) == 1


@both_engines
def test_excluded_pods_survive(engine: str, tmp_path: Path, two_kept: set[str]) -> None:
    (expected,) = set(_pods()) - two_kept
    code, data = _run(engine, tmp_path, percent=100)
    assert data["injection"]["targets"] == [expected], data
    assert data["before"]["ready"] == [expected]
    assert code == 0, data
    assert two_kept < set(_pods())


@both_engines
def test_a_run_that_would_break_the_budget_changes_nothing(engine: str, tmp_path: Path) -> None:
    lh.wait(_settled, 120, "the demo pods to be ready")
    before = set(_pods())
    code, data = _run(engine, tmp_path, percent=67)
    assert code == 1
    assert data["status"] == "failed"
    assert "PodDisruptionBudget 'demo', which now allows 1" in data["error"]
    assert set(_pods()) == before
    assert lh.entries(CONTEXT) == []


@both_engines
def test_only_a_workload_that_opted_in_is_hit(engine: str, tmp_path: Path) -> None:
    lh.wait(_settled, 120, "the demo pods to be ready")
    before = _pods()
    code, data = _run(engine, tmp_path / "out", optInLabel="chaos=allowed")
    assert code == 1
    assert (data["status"], data["restore"]) == ("failed", None), data
    assert "labelled chaos=allowed" in data["error"]
    assert set(_pods()) == set(before)
    assert lh.entries(CONTEXT) == []

    code, data = _run(engine, tmp_path / "in", optInLabel="app=demo")
    assert code == 0, data
    (kill,) = data["injection"]["details"]["kills"]
    assert kill["uid"] == before[kill["pod"]].metadata.uid
    assert kill["node"] == before[kill["pod"]].spec.node_name
    assert kill["owner"].startswith("replicaset/demo-")
