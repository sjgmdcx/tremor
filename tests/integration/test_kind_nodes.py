"""End-to-end node faults against a real kind cluster with two workers.

Opt-in: set TREMOR_KIND_NODES=1 after `make kind-nodes-up` (see README). The
cluster must be created from examples/kind/nodes/cluster.yaml. Only cordon and
drain are tested here: host-stress needs chaosd, so it is in test_kind_runtime.py, and
node-stop needs a cloud account, so it is in the opt-in tests/live/test_aws_vm.py.
Never point this at a cluster you do not own.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.engines.nodes import CORDON_ANNOTATION, RUN_ID_ANNOTATION
from tremor.resources import to_flat

from . import ledger_helpers as lh

pytestmark = [
    pytest.mark.kind_nodes,
    pytest.mark.skipif(
        os.environ.get("TREMOR_KIND_NODES") != "1", reason="TREMOR_KIND_NODES=1 not set"
    ),
]

CONTEXT = "kind-tremor-nodes"
WORKER = "tremor-nodes-worker"
EXAMPLES = Path(__file__).parents[2] / "examples" / "kind" / "nodes"


@pytest.fixture
def allowlisted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(f"allowedContexts: [{CONTEXT}]\n", encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(path))
    return path


def _core() -> Any:
    from kubernetes import client, config

    config.load_kube_config(context=CONTEXT)  # type: ignore[no-untyped-call]
    return client.CoreV1Api()


def _node(name: str) -> Any:
    return _core().read_node(name)


def _run(file: Path, tmp_path: Path, *extra: str) -> tuple[int, dict[str, Any] | None]:
    out = tmp_path / "reports"
    code = cli.main(
        ["run", str(file), "--context", CONTEXT, "--report-dir", str(out), "--yes", *extra]
    )
    reports = list(out.rglob("report.json"))
    data = json.loads(reports[0].read_text(encoding="utf-8")) if reports else None
    return code, data


def _assert_uncordoned(name: str) -> None:
    node = _node(name)
    assert not node.spec.unschedulable
    assert CORDON_ANNOTATION not in (node.metadata.annotations or {})


def test_drain_holds_and_uncordons(allowlisted: Path, tmp_path: Path) -> None:
    code, data = _run(EXAMPLES / "drain-worker.tremor.yaml", tmp_path)

    assert data is not None
    assert data["status"] == "completed", data.get("abortReason") or data.get("error")
    assert data["verdict"] == "held"
    assert code == 0
    assert data["injection"]["targets"] == [WORKER]
    assert data["injection"]["details"]["evictions"], "expected pods to be evicted"
    assert data["restore"]["ok"] is True
    assert data["restore"]["manualActions"] == []
    _assert_uncordoned(WORKER)


def test_a_cordoned_node_says_who_cordoned_it(allowlisted: Path, tmp_path: Path) -> None:
    _, data = _run(EXAMPLES / "cordon-worker.tremor.yaml", tmp_path)
    assert data is not None
    events = [
        e
        for e in _core().list_namespaced_event("default", field_selector="source=tremor").items
        if data["runId"] in e.message
    ]
    assert {e.reason for e in events} == {"ChaosInjected", "ChaosRestored"}
    for event in events:
        assert (event.involved_object.kind, event.involved_object.name) == ("Node", WORKER)
        assert event.involved_object.uid == _node(WORKER).metadata.uid


def test_cordon_holds_and_uncordons(allowlisted: Path, tmp_path: Path) -> None:
    code, data = _run(EXAMPLES / "cordon-worker.tremor.yaml", tmp_path)

    assert data is not None
    assert data["verdict"] == "held", data.get("error")
    assert code == 0
    assert data["before"]["cordonedNodes"] == []
    _assert_uncordoned(WORKER)


def test_context_off_the_allowlist_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TREMOR_CONFIG", str(tmp_path / "absent.yaml"))
    code, data = _run(EXAMPLES / "cordon-worker.tremor.yaml", tmp_path)
    assert code == 2
    assert data is None
    _assert_uncordoned(WORKER)


def _variant(tmp_path: Path, names: list[str]) -> Path:
    data = to_flat(
        yaml.safe_load((EXAMPLES / "cordon-worker.tremor.yaml").read_text(encoding="utf-8"))
    )
    data["nodes"]["names"] = names
    path = tmp_path / "variant.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_last_ready_worker_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(f"allowedContexts: [{CONTEXT}]\nnodeFaults:\n  maxNodes: 2\n", "utf-8")
    config.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(config))
    workers = [WORKER, f"{WORKER}2"]

    code, data = _run(_variant(tmp_path, workers), tmp_path)

    assert code == 1
    assert data is not None
    assert data["status"] == "failed"
    assert "last ready" in data["error"]
    for name in workers:
        _assert_uncordoned(name)


def test_control_plane_is_refused(allowlisted: Path, tmp_path: Path) -> None:
    code, data = _run(_variant(tmp_path, ["tremor-nodes-control-plane"]), tmp_path)

    assert code == 1
    assert data is not None
    assert "control-plane" in data["error"]
    _assert_uncordoned("tremor-nodes-control-plane")


@pytest.mark.parametrize("file", ["cordon-worker.tremor.yaml", "drain-worker.tremor.yaml"])
def test_recover_uncordons_after_sigkill(file: str, allowlisted: Path, tmp_path: Path) -> None:
    """Kill Tremor outright once the worker is cordoned. recover uncordons it."""
    lh.assert_clean(CONTEXT)
    data = to_flat(yaml.safe_load((EXAMPLES / file).read_text(encoding="utf-8")))
    data["duration"] = "120s"
    exp = tmp_path / "long.tremor.yaml"
    exp.write_text(yaml.safe_dump(data), encoding="utf-8")

    lh.kill_mid_fault(
        exp,
        CONTEXT,
        tmp_path / "reports",
        lambda: _node(WORKER).spec.unschedulable,
        env={"TREMOR_CONFIG": str(allowlisted)},
    )
    node = _node(WORKER)
    assert node.spec.unschedulable
    (open_entry,) = lh.entries(CONTEXT)
    assert node.metadata.annotations[RUN_ID_ANNOTATION] == open_entry.entry.run_id

    result = lh.recover(CONTEXT)
    (report,) = result["results"]
    assert report["decision"] == "recovered"
    assert [o["result"] for o in report["outcomes"]] == ["undone"]
    _assert_uncordoned(WORKER)
    assert RUN_ID_ANNOTATION not in (_node(WORKER).metadata.annotations or {})
    lh.assert_clean(CONTEXT)
