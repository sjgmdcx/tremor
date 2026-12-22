"""The live suites' cluster checks, run on kind.

The suites in ``tests/live`` need cloud accounts and never run in CI. Running their
checks here means a mistake in a check shows up for free, not on someone's cloud bill.
Only the refusal of a control-plane fault is left out, because kind is where Tremor
allows one. Opt-in: set TREMOR_KIND_NODES=1 after `make kind-nodes-up`.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.live import clusters
from tests.live.gate import LiveConfigError
from tremor.apigroup import api_group

pytestmark = [
    pytest.mark.kind_nodes,
    pytest.mark.skipif(
        os.environ.get("TREMOR_KIND_NODES") != "1", reason="TREMOR_KIND_NODES=1 not set"
    ),
]

CONTEXT = "kind-tremor-nodes"
WORKER = "tremor-nodes-worker"


def _core() -> Any:
    from kubernetes import client

    from tremor.kube import api_client

    return client.CoreV1Api(api_client(CONTEXT))


@pytest.fixture(scope="module")
def cluster() -> Iterator[clusters.LiveCluster]:
    label = f"{api_group()}/chaos"
    _core().patch_node(WORKER, {"metadata": {"labels": {label: "allowed"}}})
    try:
        with clusters.open_cluster(CONTEXT, node=WORKER) as opened:
            yield opened
    finally:
        _core().patch_node(WORKER, {"metadata": {"labels": {label: None}}})


def test_kind_is_not_taken_for_a_managed_platform() -> None:
    with pytest.raises(LiveConfigError), clusters.open_cluster(CONTEXT, platform="eks"):
        pytest.fail("the live suite opened a cluster on the wrong platform")


def test_pod_delete(cluster: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_pod_delete(cluster, tmp_path)


def test_recover_after_a_killed_run(cluster: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_recover_after_kill(cluster, tmp_path)


def test_the_runner_pod_is_admitted(cluster: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_run_pod_is_admitted(cluster, tmp_path)


def test_cordon(cluster: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_cordon(cluster, tmp_path)


def test_drain(cluster: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_drain(cluster, tmp_path)


def test_node_stop_is_refused(cluster: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_node_stop_is_refused(cluster, tmp_path, "is not an AWS EC2 instance")


def test_the_kubelet_reports_the_nodes_load(cluster: clusters.LiveCluster) -> None:
    load = cluster.node_load()

    assert load.cores > 0
    assert load.memory > 0
