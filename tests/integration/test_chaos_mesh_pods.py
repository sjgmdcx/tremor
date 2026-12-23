"""Pod stress and container kill through Chaos Mesh on a real kind cluster.

Each test runs one shipped example and measures its effect inside the container. A run
that only reports success would not show that. Same opt-in as test_chaos_mesh.py:
``make e2e-chaos-mesh``.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor.resources import to_flat

from . import ledger_helpers as lh
from .chaos_mesh_helpers import (
    CONTEXT,
    DEMO,
    FRAGILE,
    chaos_objects,
    injected,
    kubectl,
    run_and_measure,
    seconds,
)

pytestmark = [
    pytest.mark.chaos_mesh,
    pytest.mark.skipif(
        os.environ.get("TREMOR_CHAOS_MESH") != "1", reason="TREMOR_CHAOS_MESH=1 not set"
    ),
]

EXAMPLES = Path(__file__).parents[2] / "examples" / "kind" / "pods"
MIB = 1024 * 1024


def _cgroup(name: str) -> str:
    """A file of the fragile app's own container cgroup."""
    return kubectl("exec", "deploy/fragile", "--", "cat", f"/sys/fs/cgroup/{name}").stdout


def _cores_used(over: float = 5) -> float:
    def usage() -> tuple[float, float]:
        stat = dict(line.split() for line in _cgroup("cpu.stat").splitlines())
        return time.monotonic(), int(stat["usage_usec"]) / 1e6

    (t0, used0) = usage()
    time.sleep(over)
    (t1, used1) = usage()
    return (used1 - used0) / (t1 - t0)


def _memory() -> int:
    return int(_cgroup("memory.current"))


def _web(app: str) -> dict[str, dict[str, Any]]:
    """Status of the web container, by pod name."""
    pods = json.loads(kubectl("get", "pods", "-l", f"app={app}", "-o", "json").stdout)["items"]
    return {p["metadata"]["name"]: p["status"]["containerStatuses"][0] for p in pods}


def _all_ready() -> bool:
    return all(c["ready"] for app in ("demo", "fragile") for c in _web(app).values())


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    lh.assert_clean(CONTEXT)
    lh.wait(_all_ready, 60, "both apps to be ready")
    lh.wait(lambda: seconds(DEMO) < 0.5 and seconds(FRAGILE) < 0.5, 60, "both apps to answer")
    yield
    assert chaos_objects("StressChaos") == []
    assert chaos_objects("PodChaos") == []


def _variant(tmp_path: Path, example: str, **changes: Any) -> Path:
    data = to_flat(yaml.safe_load((EXAMPLES / example).read_text("utf-8")))
    for key, value in changes.items():
        data[key] = {**data[key], **value} if isinstance(value, dict) else value
    path = tmp_path / "variant.tremor.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_cpu_stress_keeps_the_containers_cpu_busy(tmp_path: Path) -> None:
    assert _cores_used(3) < 0.2
    data, cores = run_and_measure(
        EXAMPLES / "cpu-stress.tremor.yaml", tmp_path, "StressChaos", _cores_used
    )
    # One worker at 80%. A busy CI host may give it less.
    assert 0.3 < cores < 1.2, cores
    (target,) = data["injection"]["targets"]
    assert target in _web("fragile")
    assert data["injection"]["details"]["container"] == "web"
    assert _cores_used(3) < 0.2


def _peak_memory() -> int:
    peak = 0
    for _ in range(10):
        peak = max(peak, _memory())
        time.sleep(1)
    return peak


def test_memory_stress_is_charged_to_the_container(tmp_path: Path) -> None:
    before = _memory()
    restarts = {name: web["restartCount"] for name, web in _web("fragile").items()}
    _, peak = run_and_measure(
        EXAMPLES / "memory-stress.tremor.yaml", tmp_path, "StressChaos", _peak_memory
    )
    assert peak - before > 20 * MIB, (before, peak)
    assert {name: web["restartCount"] for name, web in _web("fragile").items()} == restarts
    lh.wait(lambda: _memory() - before < 10 * MIB, 30, "the memory to be given back")


def _wait_for(check: Callable[[], bool], what: str) -> bool:
    lh.wait(check, 25, what)
    return True


def test_memory_stress_beyond_the_limit_gets_the_container_killed(tmp_path: Path) -> None:
    """The kernel kills the container and the stress together, and the kubelet restarts it."""
    before = _web("demo")
    experiment = _variant(
        tmp_path,
        "container-kill.tremor.yaml",
        fault={"type": "pod-stress", "stressor": "memory", "workers": 1, "size": "128MiB"},
        duration="30s",
    )

    def restarted() -> bool:
        return any(w["restartCount"] > before[n]["restartCount"] for n, w in _web("demo").items())

    data, _ = run_and_measure(
        experiment,
        tmp_path / "reports",
        "StressChaos",
        lambda: _wait_for(restarted, "the container to be killed"),
    )
    (target,) = data["injection"]["targets"]
    after = _web("demo")
    assert after[target]["lastState"]["terminated"]["reason"] == "OOMKilled"
    assert after[target]["restartCount"] == before[target]["restartCount"] + 1
    assert after.keys() == before.keys()


def test_container_kill_restarts_one_container_and_keeps_the_pod(tmp_path: Path) -> None:
    before = _web("demo")
    data, _ = run_and_measure(
        EXAMPLES / "container-kill.tremor.yaml", tmp_path, "PodChaos", lambda: None
    )
    (target,) = data["injection"]["targets"]
    after = _web("demo")
    assert after.keys() == before.keys()
    added = {
        name: web["restartCount"] - before[name]["restartCount"] for name, web in after.items()
    }
    assert added == {name: int(name == target) for name in before}
    assert after[target]["lastState"]["terminated"]["exitCode"] == 137


def test_recover_ends_stress_after_sigkill(tmp_path: Path) -> None:
    """Stress stays until somebody removes it, or Chaos Mesh's own time limit passes."""
    experiment = _variant(tmp_path, "cpu-stress.tremor.yaml", duration="300s")
    lh.kill_mid_fault(
        experiment,
        CONTEXT,
        tmp_path / "r",
        lambda: injected("StressChaos"),
        "--engine",
        "chaos-mesh",
    )
    assert _cores_used() > 0.3

    result = lh.recover(CONTEXT)
    (report,) = result["results"]
    assert report["decision"] == "recovered"
    assert report["outcomes"][0]["result"] == "undone"
    lh.wait(lambda: chaos_objects("StressChaos") == [], 60, "the StressChaos to go")
    assert _cores_used(3) < 0.2
    lh.assert_clean(CONTEXT)
