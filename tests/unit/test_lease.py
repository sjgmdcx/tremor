"""Leases: one run per blast radius, and one active runner."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import yaml

from tremor import lease
from tremor.lease import LeaseConflictError, blast_radius_key, lease_name, release, try_acquire
from tremor.schema import experiment_from_document

from .runner_fakes import FakeLeases

T0 = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def test_free_lease_is_created() -> None:
    api = FakeLeases()
    result = try_acquire(api, "ns", "l", holder="a", duration_seconds=60, now=T0)
    assert result.acquired
    assert api.objects["ns/l"]["spec"]["holderIdentity"] == "a"
    assert api.objects["ns/l"]["spec"]["leaseDurationSeconds"] == 60


def test_held_lease_is_refused_with_its_holder() -> None:
    api = FakeLeases()
    try_acquire(api, "ns", "l", holder="a", duration_seconds=60, now=T0)
    result = try_acquire(api, "ns", "l", holder="b", duration_seconds=60, now=T0)
    assert not result.acquired
    assert result.holder == "a"


def test_holder_renews_its_own_lease() -> None:
    api = FakeLeases()
    try_acquire(api, "ns", "l", holder="a", duration_seconds=60, now=T0)
    later = T0 + timedelta(seconds=50)
    assert try_acquire(api, "ns", "l", holder="a", duration_seconds=60, now=later).acquired
    assert api.objects["ns/l"]["spec"]["renewTime"] == lease.micro_time(later)
    # Renewed, so still held by a at 100 seconds.
    assert not try_acquire(
        api, "ns", "l", holder="b", duration_seconds=60, now=T0 + timedelta(seconds=100)
    ).acquired


def test_expired_lease_is_taken_over() -> None:
    api = FakeLeases()
    try_acquire(api, "ns", "l", holder="a", duration_seconds=60, now=T0)
    result = try_acquire(
        api, "ns", "l", holder="b", duration_seconds=60, now=T0 + timedelta(seconds=61)
    )
    assert result.acquired
    assert api.objects["ns/l"]["spec"]["holderIdentity"] == "b"


def test_released_lease_is_free() -> None:
    api = FakeLeases()
    try_acquire(api, "ns", "l", holder="a", duration_seconds=60, now=T0)
    release(api, "ns", "l", holder="a")
    assert try_acquire(api, "ns", "l", holder="b", duration_seconds=60, now=T0).acquired


def test_release_by_someone_else_does_nothing() -> None:
    api = FakeLeases()
    try_acquire(api, "ns", "l", holder="a", duration_seconds=60, now=T0)
    release(api, "ns", "l", holder="b")
    assert api.objects["ns/l"]["spec"]["holderIdentity"] == "a"


def test_lost_race_on_create_is_a_refusal() -> None:
    api = FakeLeases(conflict_next=True)
    result = try_acquire(api, "ns", "l", holder="a", duration_seconds=60, now=T0)
    assert not result.acquired


def test_conflict_error_is_a_lease_error() -> None:
    assert issubclass(LeaseConflictError, lease.LeaseError)


def test_lease_names_are_valid_and_stable() -> None:
    name = lease_name("pods/tremor-demo")
    assert name.startswith("tremor-blast-")
    assert len(name) <= 63
    assert name == lease_name("pods/tremor-demo")
    assert name != lease_name("pods/other")


def _exp(valid_yaml: str, **changes: object) -> object:
    data = yaml.safe_load(valid_yaml)
    data.update(changes)
    return experiment_from_document(data)


def test_pod_faults_share_a_key_per_namespace(valid_yaml: str) -> None:
    exp = experiment_from_document(yaml.safe_load(valid_yaml))
    assert blast_radius_key(exp) == "namespace/tremor-demo"


@pytest.mark.parametrize("fault", ["node-cordon", "node-drain"])
def test_node_faults_share_one_cluster_key(valid_yaml: str, fault: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = {"type": fault}
    data["nodes"] = {"names": ["worker-1"]}
    exp = experiment_from_document(data)
    assert blast_radius_key(exp) == "nodes"
