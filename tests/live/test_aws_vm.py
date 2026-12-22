"""Stopping and starting a real EC2 instance. Opt-in; see docs/live-tests.md.

The first test needs only an instance. The second runs the whole ``node-stop`` fault, so
the instance must also be a node of a cluster, and one that nothing would replace: an
EKS managed node group will not do.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.live import aws, clusters
from tests.live.gate import REGION_VAR, LiveConfigError, settings, skip_reason
from tremor.engines.base import EngineError, UndoAction
from tremor.engines.cloud import AwsEc2Adapter
from tremor.engines.nodes import vm_undoer
from tremor.kube import api_client

SKIP = skip_reason(os.environ, "aws-vm")
pytestmark = [pytest.mark.live_aws_vm, pytest.mark.skipif(SKIP is not None, reason=SKIP or "")]


@pytest.fixture(scope="module")
def values() -> dict[str, str]:
    return settings(os.environ, "aws-vm")


@pytest.fixture
def ec2(values: dict[str, str]) -> Iterator[Any]:
    """An EC2 client, once the instance is known to be safe. It is running again afterwards."""
    client = aws.session(values[REGION_VAR]).client("ec2")
    name = values["TREMOR_LIVE_AWS_VM_INSTANCE"]
    aws.require_test_instance(aws.instance(client, name))
    try:
        yield client
    finally:
        aws.ensure_running(client, name)


def test_the_adapter_stops_an_instance_and_recovery_starts_it(
    ec2: Any, values: dict[str, str]
) -> None:
    name = values["TREMOR_LIVE_AWS_VM_INSTANCE"]
    zone = aws.instance(ec2, name)["Placement"]["AvailabilityZone"]
    adapter = AwsEc2Adapter()

    ref = adapter.parse_provider_id(f"aws:///{zone}/{name}")
    assert ref.region == values[REGION_VAR]
    before = adapter.describe(ref)
    assert before.state == "running"
    if before.auto_scaled:
        raise LiveConfigError(f"instance {name} would be replaced, not started again")

    adapter.stop(ref)
    undo = vm_undoer(lambda _provider: adapter)
    action = UndoAction(
        kind="start-vm",
        label="start",
        manual=adapter.manual_start(ref),
        params={"provider": "aws", "instanceId": name, "region": ref.region, "node": ""},
    )
    # What recover does if it is run too early: say so, and leave the instance alone.
    with pytest.raises(EngineError, match="stopping"):
        undo(action)

    aws.wait_for_state(ec2, name, "stopped")
    assert adapter.describe(ref).state == "stopped"
    assert undo(action)[0] == "undone"
    aws.wait_for_state(ec2, name, "running")
    assert undo(action)[0] == "already-undone"


def test_node_stop_holds_and_the_node_comes_back(
    ec2: Any, values: dict[str, str], tmp_path: Path
) -> None:
    context = values.get("TREMOR_LIVE_AWS_VM_CONTEXT")
    if context is None:
        pytest.skip("TREMOR_LIVE_AWS_VM_CONTEXT not set, so no node to stop")
    from kubernetes import client

    name = values["TREMOR_LIVE_AWS_VM_INSTANCE"]
    core: Any = client.CoreV1Api(api_client(context))
    nodes = [
        n.metadata.name
        for n in core.list_node().items
        if (n.spec.provider_id or "").endswith(f"/{name}")
    ]
    if len(nodes) != 1:
        raise LiveConfigError(f"instance {name} is not a node of context {context!r}")

    with clusters.open_cluster(context, node=nodes[0]) as cluster:
        clusters.check_node_stop(cluster, tmp_path)
    assert aws.state_of(ec2, name) == "running"
