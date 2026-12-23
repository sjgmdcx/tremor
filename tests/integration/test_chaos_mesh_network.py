"""Network faults through Chaos Mesh on a real kind cluster.

Each test runs one shipped example and measures, while the fault is on, that the traffic
really changed. A run that only reports success would not show that. Same opt-in as
test_chaos_mesh.py: ``make e2e-chaos-mesh``.
"""

from __future__ import annotations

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

EXAMPLES = Path(__file__).parents[2] / "examples" / "kind" / "network"
BLOB_KIB = 256


def _injected() -> bool:
    return injected("NetworkChaos")


def _demo_calls_fragile() -> tuple[bool, float]:
    """Whether a demo pod gets an answer from the fragile Service, and how long it took."""
    started = time.monotonic()
    call = ["wget", "-q", "-T", "4", "-O", "/dev/null", "http://fragile/"]
    out = kubectl("exec", "deploy/demo", "--", *call, check=False)
    return out.returncode == 0, time.monotonic() - started


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    lh.assert_clean(CONTEXT)
    lh.wait(lambda: seconds(DEMO) < 0.2 and seconds(FRAGILE) < 0.2, 60, "both apps to be quick")
    yield
    assert chaos_objects("NetworkChaos") == []


def _run_and_measure(
    experiment: Path, reports: Path, measure: Callable[[], Any]
) -> tuple[dict[str, Any], Any]:
    return run_and_measure(experiment, reports, "NetworkChaos", measure)


def _peer_latency(tmp_path: Path, duration: str) -> Path:
    """One second of latency between the demo and fragile apps only."""
    data = to_flat(yaml.safe_load((EXAMPLES / "partition.tremor.yaml").read_text("utf-8")))
    data["fault"] = {**data["fault"], "type": "network-latency", "latency": "1s"}
    data["duration"] = duration
    path = tmp_path / "peer-latency.tremor.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_latency_slows_every_answer(tmp_path: Path) -> None:
    data, taken = _run_and_measure(
        EXAMPLES / "latency.tremor.yaml", tmp_path, lambda: [seconds(FRAGILE) for _ in range(5)]
    )
    # The handshake and the answer each wait at least 250ms (300ms less the jitter).
    assert min(taken) > 0.45, taken
    assert len(data["injection"]["targets"]) == 1
    assert seconds(FRAGILE) < 0.2


def test_loss_forces_retransmission(tmp_path: Path) -> None:
    _, taken = _run_and_measure(
        EXAMPLES / "loss.tremor.yaml", tmp_path, lambda: [seconds(FRAGILE) for _ in range(80)]
    )
    # A lost packet costs at least the 200ms minimum retransmission timeout. About one
    # request in five loses one, and the rest stay quick.
    slow = [s for s in taken if s > 0.15]
    assert 3 <= len(slow) <= 60, taken


def test_partition_cuts_the_peer_and_nothing_else(tmp_path: Path) -> None:
    assert _demo_calls_fragile()[0]
    data, (peer, others) = _run_and_measure(
        EXAMPLES / "partition.tremor.yaml",
        tmp_path,
        lambda: (_demo_calls_fragile(), (seconds(DEMO), seconds(FRAGILE))),
    )
    assert not peer[0], "a demo pod still reached the fragile app"
    assert max(others) < 0.5, others
    assert len(data["injection"]["targets"]) == 3
    (fragile,) = data["injection"]["details"]["peers"]
    assert fragile.startswith("fragile-")
    assert _demo_calls_fragile()[0]


def test_bandwidth_caps_a_download(tmp_path: Path) -> None:
    blob = f"dd if=/dev/zero of=/usr/share/nginx/html/blob bs=1024 count={BLOB_KIB}"
    kubectl("exec", "deploy/fragile", "--", "sh", "-c", blob)
    assert seconds(FRAGILE + "blob") < 0.5
    _, taken = _run_and_measure(
        EXAMPLES / "bandwidth.tremor.yaml", tmp_path, lambda: seconds(FRAGILE + "blob")
    )
    # 256 KiB is 2.1 seconds at 1mbit, less what the token bucket lets through at once.
    assert 1.5 < taken < 6, taken
    assert seconds(FRAGILE + "blob") < 0.5


def test_peer_latency_reaches_traffic_that_goes_through_a_service(tmp_path: Path) -> None:
    """Packets to a Service do not carry the peer pod's address when they leave, so this
    fails if the fault is applied only at the target's end."""
    experiment = _peer_latency(tmp_path, "25s")
    _, (peer, demo) = _run_and_measure(
        experiment, tmp_path / "reports", lambda: (_demo_calls_fragile(), seconds(DEMO))
    )
    assert peer[0]
    assert peer[1] > 1.9, peer
    assert demo < 0.5, "traffic that does not involve the peer was slowed"


def test_recover_ends_a_network_fault_after_sigkill(tmp_path: Path) -> None:
    """Unlike a killed pod, a network fault stays until somebody removes it."""
    experiment = _peer_latency(tmp_path, "300s")
    lh.kill_mid_fault(experiment, CONTEXT, tmp_path / "r", _injected, "--engine", "chaos-mesh")
    assert _demo_calls_fragile()[1] > 1.9

    result = lh.recover(CONTEXT)
    (report,) = result["results"]
    assert report["decision"] == "recovered"
    assert report["outcomes"][0]["result"] == "undone"
    lh.wait(lambda: chaos_objects("NetworkChaos") == [], 60, "the NetworkChaos to go")
    ok, taken = _demo_calls_fragile()
    assert ok
    assert taken < 1.5
    lh.assert_clean(CONTEXT)
