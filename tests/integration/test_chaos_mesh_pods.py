"""Pod stress and container kill through Chaos Mesh on a real kind cluster.

Each test runs one shipped example and measures its effect inside the container. A run
that only reports success would not show that. Same opt-in as test_chaos_mesh.py:
``make e2e-chaos-mesh``.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from . import ledger_helpers as lh
from .chaos_mesh_helpers import chaos_objects, injected, run_and_measure
from .fault_measures import (
    CONTEXT,
    DEMO,
    FRAGILE,
    MIB,
    all_ready,
    cores_used,
    memory,
    peak_memory,
    seconds,
    variant,
    web_containers,
)

pytestmark = [
    pytest.mark.chaos_mesh,
    pytest.mark.skipif(
        os.environ.get("TREMOR_CHAOS_MESH") != "1", reason="TREMOR_CHAOS_MESH=1 not set"
    ),
]

EXAMPLES = Path(__file__).parents[2] / "examples" / "kind" / "pods"


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    lh.assert_clean(CONTEXT)
    lh.wait(all_ready, 60, "both apps to be ready")
    lh.wait(lambda: seconds(DEMO) < 0.5 and seconds(FRAGILE) < 0.5, 60, "both apps to answer")
    yield
    assert chaos_objects("StressChaos") == []
    assert chaos_objects("PodChaos") == []


def test_cpu_stress_keeps_the_containers_cpu_busy(tmp_path: Path) -> None:
    assert cores_used(3) < 0.2
    data, cores = run_and_measure(
        EXAMPLES / "cpu-stress.tremor.yaml", tmp_path, "StressChaos", cores_used
    )
    # One worker at 80%. A busy CI host may give it less.
    assert 0.3 < cores < 1.2, cores
    (target,) = data["injection"]["targets"]
    assert target in web_containers("fragile")
    assert data["injection"]["details"]["container"] == "web"
    assert cores_used(3) < 0.2


def test_memory_stress_is_charged_to_the_container(tmp_path: Path) -> None:
    before = memory()
    restarts = {name: c["restartCount"] for name, c in web_containers("fragile").items()}
    _, peak = run_and_measure(
        EXAMPLES / "memory-stress.tremor.yaml", tmp_path, "StressChaos", peak_memory
    )
    assert peak - before > 20 * MIB, (before, peak)
    assert {
        name: web["restartCount"] for name, web in web_containers("fragile").items()
    } == restarts
    lh.wait(lambda: memory() - before < 10 * MIB, 30, "the memory to be given back")


def _wait_for(check: Callable[[], bool], what: str) -> bool:
    lh.wait(check, 25, what)
    return True


def test_memory_stress_beyond_the_limit_gets_the_container_killed(tmp_path: Path) -> None:
    """The kernel kills the container and the stress together, and the kubelet restarts it."""
    before = web_containers("demo")
    experiment = variant(
        tmp_path,
        EXAMPLES / "container-kill.tremor.yaml",
        fault={"type": "pod-stress", "stressor": "memory", "workers": 1, "size": "128MiB"},
        duration="30s",
    )

    def restarted() -> bool:
        return any(
            w["restartCount"] > before[n]["restartCount"] for n, w in web_containers("demo").items()
        )

    data, _ = run_and_measure(
        experiment,
        tmp_path / "reports",
        "StressChaos",
        lambda: _wait_for(restarted, "the container to be killed"),
    )
    (target,) = data["injection"]["targets"]
    after = web_containers("demo")
    assert after[target]["lastState"]["terminated"]["reason"] == "OOMKilled"
    assert after[target]["restartCount"] == before[target]["restartCount"] + 1
    assert after.keys() == before.keys()


def test_container_kill_restarts_one_container_and_keeps_the_pod(tmp_path: Path) -> None:
    before = web_containers("demo")
    data, _ = run_and_measure(
        EXAMPLES / "container-kill.tremor.yaml", tmp_path, "PodChaos", lambda: None
    )
    (target,) = data["injection"]["targets"]
    after = web_containers("demo")
    assert after.keys() == before.keys()
    added = {
        name: web["restartCount"] - before[name]["restartCount"] for name, web in after.items()
    }
    assert added == {name: int(name == target) for name in before}
    assert after[target]["lastState"]["terminated"]["exitCode"] == 137


def test_recover_ends_stress_after_sigkill(tmp_path: Path) -> None:
    """Stress stays until somebody removes it, or Chaos Mesh's own time limit passes."""
    experiment = variant(tmp_path, EXAMPLES / "cpu-stress.tremor.yaml", duration="300s")
    lh.kill_mid_fault(
        experiment,
        CONTEXT,
        tmp_path / "r",
        lambda: injected("StressChaos"),
        "--engine",
        "chaos-mesh",
    )
    assert cores_used() > 0.3

    result = lh.recover(CONTEXT)
    (report,) = result["results"]
    assert report["decision"] == "recovered"
    assert report["outcomes"][0]["result"] == "undone"
    lh.wait(lambda: chaos_objects("StressChaos") == [], 60, "the StressChaos to go")
    assert cores_used(3) < 0.2
    lh.assert_clean(CONTEXT)
