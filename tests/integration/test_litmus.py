"""Faults through LitmusChaos on a real kind cluster.

Each test runs an example that also runs through Chaos Mesh, and measures the effect from
outside Litmus. Litmus's pods run with the account in examples/kind/litmus, which can only
look up pods in the demo namespace.

Opt-in: ``make kind-up e2e-litmus``. Never point this at a cluster you do not own.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor.resources import to_flat

from . import ledger_helpers as lh
from .fault_measures import (
    CONTEXT,
    DEMO,
    EXAMPLES,
    FRAGILE,
    MIB,
    all_ready,
    cores_used,
    demo_calls_fragile,
    kubectl,
    memory,
    peak_memory,
    peer_latency,
    run_and_measure,
    seconds,
    variant,
    web_containers,
)

pytestmark = [
    pytest.mark.litmus,
    pytest.mark.skipif(os.environ.get("TREMOR_LITMUS") != "1", reason="TREMOR_LITMUS=1 not set"),
]

NETWORK, PODS = EXAMPLES / "network", EXAMPLES / "pods"
BLOB_KIB = 256


def _litmus(kind: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = json.loads(
        kubectl("-n", "litmus", "get", kind, "-o", "json").stdout
    )["items"]
    return items


def _injected() -> bool:
    """Whether Litmus has every pod of every ChaosEngine down as hit."""
    results = {r["metadata"]["name"]: r["metadata"] for r in _litmus("chaosresults")}
    engines = _litmus("chaosengines")
    for engine in engines:
        spec = engine["spec"]
        result = f"{engine['metadata']['name']}-{spec['experiments'][0]['name']}"
        notes = results.get(result, {}).get("annotations") or {}
        pods = spec["selectors"]["pods"][0]["names"].split(",")
        if any(notes.get(f"pod/{pod}") != "injected" for pod in pods):
            return False
    return bool(engines)


def _nothing_left() -> bool:
    ours = [p["metadata"]["name"] for p in _litmus("pods") if _is_a_runs(p)]
    return ours == _litmus("chaosengines") == _litmus("chaosresults") == []


def _is_a_runs(pod: dict[str, Any]) -> bool:
    """Not the operator's own, which stays."""
    return not pod["metadata"]["name"].startswith("litmus-")


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    lh.assert_clean(CONTEXT)
    lh.wait(all_ready, 90, "both apps to be ready")
    lh.wait(lambda: seconds(DEMO) < 0.2 and seconds(FRAGILE) < 0.2, 60, "both apps to be quick")
    yield
    assert _litmus("chaosengines") == []
    assert _litmus("chaosresults") == []
    lh.wait(_nothing_left, 60, "Litmus's pods to go")


def _run(
    experiment: Path,
    reports: Path,
    measure: Callable[[], Any],
    *,
    on: Callable[[], bool] = _injected,
) -> tuple[dict[str, Any], Any]:
    return run_and_measure(experiment, reports, "litmus", "ChaosEngine", on, measure)


def test_latency_slows_every_answer(tmp_path: Path) -> None:
    data, taken = _run(
        NETWORK / "latency.tremor.yaml", tmp_path, lambda: [seconds(FRAGILE) for _ in range(5)]
    )
    # The handshake and the answer each wait at least 250ms (300ms less the jitter).
    assert min(taken) > 0.45, taken
    assert len(data["injection"]["targets"]) == 1
    assert seconds(FRAGILE) < 0.2


def test_loss_forces_retransmission(tmp_path: Path) -> None:
    _, taken = _run(
        NETWORK / "loss.tremor.yaml", tmp_path, lambda: [seconds(FRAGILE) for _ in range(80)]
    )
    # A lost packet costs at least the 200ms minimum retransmission timeout.
    slow = [s for s in taken if s > 0.15]
    assert 3 <= len(slow) <= 60, taken


def test_bandwidth_caps_a_download(tmp_path: Path) -> None:
    blob = f"dd if=/dev/zero of=/usr/share/nginx/html/blob bs=1024 count={BLOB_KIB}"
    kubectl("exec", "deploy/fragile", "--", "sh", "-c", blob)
    assert seconds(FRAGILE + "blob") < 0.5
    _, taken = _run(NETWORK / "bandwidth.tremor.yaml", tmp_path, lambda: seconds(FRAGILE + "blob"))
    # 256 KiB is 2.1 seconds at 1mbit, less what the token bucket lets through at once.
    assert 1.5 < taken < 6, taken
    assert seconds(FRAGILE + "blob") < 0.5


def test_a_peer_is_slowed_through_its_service_and_nobody_else_is(tmp_path: Path) -> None:
    """Three targets and a peer, so two ChaosEngines and helpers in both."""
    data, (peer, demo) = _run(
        peer_latency(tmp_path, "25s"),
        tmp_path / "reports",
        lambda: (demo_calls_fragile(), seconds(DEMO)),
    )
    assert len(data["injection"]["targets"]) == 3
    assert peer[0]
    assert peer[1] > 1.9, peer
    assert demo < 0.5, "traffic that does not involve the peer was slowed"
    assert demo_calls_fragile()[1] < 1.5


def test_full_loss_cuts_the_peer_off(tmp_path: Path) -> None:
    """What to use for a partition, which Litmus has no way to make."""
    data = to_flat(yaml.safe_load((NETWORK / "partition.tremor.yaml").read_text("utf-8")))
    data["fault"] = {**data["fault"], "type": "network-loss", "percent": 100}
    experiment = tmp_path / "cut.tremor.yaml"
    experiment.write_text(yaml.safe_dump(data), encoding="utf-8")
    _, (peer, demo) = _run(
        experiment, tmp_path / "reports", lambda: (demo_calls_fragile(), seconds(DEMO))
    )
    assert not peer[0], "a demo pod still reached the fragile app"
    assert demo < 0.5
    assert demo_calls_fragile()[0]


def test_cpu_stress_keeps_the_containers_cpu_busy(tmp_path: Path) -> None:
    assert cores_used(3) < 0.2
    data, cores = _run(PODS / "cpu-stress.tremor.yaml", tmp_path, cores_used)
    # One worker at 80%. A busy CI host may give it less.
    assert 0.3 < cores < 1.2, cores
    assert data["injection"]["details"]["container"] == "web"
    assert cores_used(3) < 0.2


def test_memory_stress_is_charged_to_the_container(tmp_path: Path) -> None:
    before = memory()
    restarts = {name: c["restartCount"] for name, c in web_containers("fragile").items()}
    _, peak = _run(PODS / "memory-stress.tremor.yaml", tmp_path, peak_memory)
    assert peak - before > 20 * MIB, (before, peak)
    after = {name: c["restartCount"] for name, c in web_containers("fragile").items()}
    assert after == restarts
    lh.wait(lambda: memory() - before < 10 * MIB, 30, "the memory to be given back")


def test_memory_stress_beyond_the_limit_gets_the_container_killed(tmp_path: Path) -> None:
    before = web_containers("demo")
    experiment = variant(
        tmp_path,
        PODS / "container-kill.tremor.yaml",
        fault={"type": "pod-stress", "stressor": "memory", "workers": 1, "size": "128MiB"},
        duration="30s",
    )

    def restarted() -> bool:
        now = web_containers("demo")
        return any(c["restartCount"] > before[n]["restartCount"] for n, c in now.items())

    data, _ = _run(experiment, tmp_path / "reports", lambda: None, on=restarted)
    (target,) = data["injection"]["targets"]
    after = web_containers("demo")
    assert after[target]["lastState"]["terminated"]["reason"] == "OOMKilled"
    assert after.keys() == before.keys()


def test_container_kill_restarts_one_container_and_keeps_the_pod(tmp_path: Path) -> None:
    before = web_containers("demo")
    data, _ = _run(
        PODS / "container-kill.tremor.yaml",
        tmp_path,
        lambda: None,
        on=lambda: bool(_litmus("chaosengines")),
    )
    (target,) = data["injection"]["targets"]
    after = web_containers("demo")
    assert after.keys() == before.keys()
    added = {name: c["restartCount"] - before[name]["restartCount"] for name, c in after.items()}
    assert added == {name: int(name == target) for name in before}
    assert after[target]["lastState"]["terminated"]["exitCode"] == 137


def _recover() -> None:
    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered"
    assert {o["result"] for o in report["outcomes"]} == {"undone"}
    lh.assert_clean(CONTEXT)


def test_recover_ends_a_network_fault_after_sigkill(tmp_path: Path) -> None:
    experiment = peer_latency(tmp_path, "300s")
    lh.kill_mid_fault(experiment, CONTEXT, tmp_path / "r", _injected, "--engine", "litmus")
    assert demo_calls_fragile()[1] > 1.9
    _recover()
    ok, taken = demo_calls_fragile()
    assert ok
    assert taken < 1.5


def test_recover_ends_stress_after_sigkill(tmp_path: Path) -> None:
    experiment = variant(tmp_path, PODS / "cpu-stress.tremor.yaml", duration="300s")
    lh.kill_mid_fault(experiment, CONTEXT, tmp_path / "r", _injected, "--engine", "litmus")
    assert cores_used() > 0.3
    _recover()
    assert cores_used(3) < 0.2
