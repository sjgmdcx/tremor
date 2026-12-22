"""Tremor against real EKS, GKE, AKS and OpenShift clusters. Opt-in; see docs/live-tests.md.

CI runs the same checks on kind (``tests/integration/test_kind_live_checks.py``),
apart from the refusals, which only a managed platform can show.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.live import clusters
from tests.live.gate import SUITES, settings, skip_reason

PLATFORMS = ("eks", "gke", "aks", "openshift")
#: Why node-stop refuses an ordinary node there. OpenShift is left out: it runs on many
#: clouds, and its AWS machines are not in an Auto Scaling group, so nothing refuses them.
NODE_STOP_REFUSALS = {
    "eks": "belongs to an Auto Scaling group",
    "gke": "is not an AWS EC2 instance",
    "aks": "is not an AWS EC2 instance",
}


@pytest.fixture(
    scope="module",
    params=[
        pytest.param(
            name,
            marks=[
                getattr(pytest.mark, SUITES[name].marker),
                pytest.mark.skipif(
                    skip_reason(os.environ, name) is not None,
                    reason=skip_reason(os.environ, name) or "",
                ),
            ],
        )
        for name in PLATFORMS
    ],
)
def cluster(request: pytest.FixtureRequest) -> Iterator[clusters.LiveCluster]:
    name: str = request.param
    values = settings(os.environ, name)
    prefix = f"TREMOR_LIVE_{name.upper()}"
    with clusters.open_cluster(
        values[f"{prefix}_CONTEXT"], platform=name, node=values.get(f"{prefix}_NODE")
    ) as opened:
        yield opened


@pytest.fixture
def with_node(cluster: clusters.LiveCluster) -> clusters.LiveCluster:
    if cluster.node is None:
        pytest.skip(f"no node named for {cluster.platform}")
    return cluster


def test_pod_delete_holds(cluster: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_pod_delete(cluster, tmp_path)


def test_recover_after_a_killed_run(cluster: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_recover_after_kill(cluster, tmp_path)


def test_the_runner_pod_is_admitted(cluster: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_run_pod_is_admitted(cluster, tmp_path)


def test_control_plane_stop_is_refused(cluster: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_control_plane_stop_is_refused(cluster, tmp_path)


def test_cordon_holds(with_node: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_cordon(with_node, tmp_path)


def test_drain_holds(with_node: clusters.LiveCluster, tmp_path: Path) -> None:
    clusters.check_drain(with_node, tmp_path)


def test_node_stop_is_refused(with_node: clusters.LiveCluster, tmp_path: Path) -> None:
    reason = NODE_STOP_REFUSALS.get(str(with_node.platform))
    if reason is None:
        pytest.skip(f"nothing refuses node-stop on {with_node.platform}")
    clusters.check_node_stop_is_refused(with_node, tmp_path, reason)
