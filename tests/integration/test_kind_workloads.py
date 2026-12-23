"""Scale-down and rollout restart against a real kind cluster, and their recovery.

Opt-in like test_kind.py: set TREMOR_KIND=1 after `make kind-up` and `make demo-up`.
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
from tremor.engines.workloads import RESTART_ANNOTATION
from tremor.resources import to_flat

from . import ledger_helpers as lh

pytestmark = [
    pytest.mark.kind,
    pytest.mark.skipif(os.environ.get("TREMOR_KIND") != "1", reason="TREMOR_KIND=1 not set"),
]

EXAMPLES = Path(__file__).parents[2] / "examples" / "kind"
CONTEXT, NAMESPACE = "kind-tremor", "tremor-demo"


def _client(kind: str) -> Any:
    from kubernetes import client, config

    api = config.new_client_from_config(context=CONTEXT)  # type: ignore[no-untyped-call]
    return getattr(client, kind)(api)


def _demo() -> Any:
    return _client("AppsV1Api").read_namespaced_deployment("demo", NAMESPACE)


def _pods() -> set[str]:
    resp = _client("CoreV1Api").list_namespaced_pod(NAMESPACE, label_selector="app=demo")
    return {p.metadata.name for p in resp.items if p.metadata.deletion_timestamp is None}


def _stamp() -> str | None:
    found = (_demo().spec.template.metadata.annotations or {}).get(RESTART_ANNOTATION)
    return None if found is None else str(found)


def _settled() -> bool:
    status = _demo().status
    return bool(status.replicas == status.updated_replicas == status.available_replicas == 3)


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    lh.assert_clean(CONTEXT)
    lh.wait(_settled, 120, "the demo Deployment to settle")
    yield
    lh.prune(CONTEXT)


@pytest.fixture
def no_room() -> Iterator[None]:
    """A quota at the current pod count, so a rolling restart can never add its first pod."""
    core = _client("CoreV1Api")
    count = len(core.list_namespaced_pod(NAMESPACE).items)
    body = {"metadata": {"name": "tremor-no-room"}, "spec": {"hard": {"pods": str(count)}}}
    core.create_namespaced_resource_quota(NAMESPACE, body)

    def enforced() -> bool:
        quota = core.read_namespaced_resource_quota("tremor-no-room", NAMESPACE)
        return (quota.status.used or {}).get("pods") == str(count)

    lh.wait(enforced, 60, "the quota to count the pods")
    yield
    core.delete_namespaced_resource_quota("tremor-no-room", NAMESPACE)


def _write(name: str, tmp_path: Path, **changes: Any) -> Path:
    data = to_flat(yaml.safe_load((EXAMPLES / name).read_text(encoding="utf-8")))
    data.update(changes)
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _run(path: Path, tmp_path: Path) -> tuple[int, dict[str, Any]]:
    out = tmp_path / "reports"
    code = cli.main(["run", str(path), "--context", CONTEXT, "--report-dir", str(out), "--yes"])
    (report,) = out.rglob("report.json")
    return code, json.loads(report.read_text(encoding="utf-8"))


def test_scale_down_holds_and_scales_back(tmp_path: Path) -> None:
    code, data = _run(EXAMPLES / "demo-scale-down.tremor.yaml", tmp_path)
    assert data["verdict"] == "held", data
    assert code == 0
    assert data["injection"]["details"] == {"replicasBefore": 3, "replicasDuring": 1}
    assert _demo().spec.replicas == 3
    assert len(data["after"]["ready"]) == 3
    assert lh.entries(CONTEXT) == []


def test_rollout_restart_replaces_every_pod(tmp_path: Path) -> None:
    before = _pods()
    code, data = _run(EXAMPLES / "demo-rollout-restart.tremor.yaml", tmp_path)
    assert data["verdict"] == "held", data
    assert code == 0
    assert _stamp() == data["injection"]["details"]["restartedAt"]
    assert not before & _pods()
    assert lh.entries(CONTEXT) == []


def test_a_restart_that_cannot_finish_is_rolled_back(tmp_path: Path, no_room: None) -> None:
    before, stamp = _pods(), _stamp()
    path = _write(
        "demo-rollout-restart.tremor.yaml",
        tmp_path,
        duration="5s",
        restore={"timeoutSeconds": 10},
    )
    code, data = _run(path, tmp_path)
    assert code != 0
    assert data["verdict"] == "refuted", data
    assert "did not finish" in data["restore"]["detail"]
    # Back on the old template, so the old pods were kept rather than replaced again.
    assert _stamp() == stamp
    lh.wait(_settled, 30, "the rollback to settle")
    assert _pods() == before

    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered"
    assert [o["result"] for o in report["outcomes"]] == ["already-undone"]


def test_recover_after_sigkill_mid_scale_down(tmp_path: Path) -> None:
    path = _write("demo-scale-down.tremor.yaml", tmp_path, duration="120s")
    lh.kill_mid_fault(path, CONTEXT, tmp_path / "r", lambda: _demo().spec.replicas == 1)
    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered"
    assert [o["result"] for o in report["outcomes"]] == ["undone"]
    assert _demo().spec.replicas == 3
    lh.wait(_settled, 90, "the demo pods to come back")


def test_recover_after_sigkill_mid_restart(tmp_path: Path, no_room: None) -> None:
    before, stamp = _pods(), _stamp()
    path = _write("demo-rollout-restart.tremor.yaml", tmp_path, duration="120s")
    lh.kill_mid_fault(path, CONTEXT, tmp_path / "r", lambda: _stamp() != stamp)
    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered"
    assert [o["result"] for o in report["outcomes"]] == ["undone"]
    assert _stamp() == stamp
    lh.wait(_settled, 30, "the rollback to settle")
    assert _pods() == before
