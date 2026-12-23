"""Network faults in the experiment schema: latency, loss, partition and bandwidth."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.schema import (
    NETWORK_FAULT_TYPES,
    NetworkBandwidthFault,
    NetworkLatencyFault,
    NetworkLossFault,
    NetworkPartitionFault,
    is_network_fault,
    parse_experiment,
)
from tremor.sensitivity import INTERNAL, KEY

PEER_PODS = {"labelSelector": "app=db"}


def _parse(valid_yaml: str, fault: dict[str, Any]) -> Any:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    return parse_experiment(yaml.safe_dump(data))


@pytest.mark.parametrize(
    ("fault", "model"),
    [
        ({"type": "network-latency", "latency": "200ms"}, NetworkLatencyFault),
        ({"type": "network-loss", "percent": 12.5}, NetworkLossFault),
        ({"type": "network-partition", "peer": PEER_PODS}, NetworkPartitionFault),
        ({"type": "network-bandwidth", "rate": "1mbit"}, NetworkBandwidthFault),
    ],
)
def test_each_network_fault_parses(valid_yaml: str, fault: dict[str, Any], model: type) -> None:
    exp = _parse(valid_yaml, fault)
    assert exp.fault.type in NETWORK_FAULT_TYPES
    assert is_network_fault(exp)
    assert isinstance(exp.fault, model)


def test_pod_delete_is_not_a_network_fault(valid_yaml: str) -> None:
    assert not is_network_fault(parse_experiment(valid_yaml))


@pytest.mark.parametrize(
    ("text", "ms"), [("200ms", 200), ("1s", 1000), ("30s", 30_000), ("1ms", 1)]
)
def test_latency_is_read_as_milliseconds(valid_yaml: str, text: str, ms: int) -> None:
    exp = _parse(valid_yaml, {"type": "network-latency", "latency": text})
    assert exp.fault.latency_ms == ms


@pytest.mark.parametrize("latency", ["0ms", "200", 200, "1.5s", "2m", "31s", "-5ms", "fast"])
def test_bad_latency_is_refused(valid_yaml: str, latency: object) -> None:
    with pytest.raises(ValidationError, match="latency"):
        _parse(valid_yaml, {"type": "network-latency", "latency": latency})


def test_jitter_cannot_exceed_latency(valid_yaml: str) -> None:
    ok = {"type": "network-latency", "latency": "100ms", "jitter": "100ms"}
    assert _parse(valid_yaml, ok).fault.jitter_ms == 100
    with pytest.raises(ValidationError, match="jitter"):
        _parse(valid_yaml, {**ok, "jitter": "101ms"})


@pytest.mark.parametrize("percent", [0, -1, 100.1, 0.01])
def test_bad_loss_is_refused(valid_yaml: str, percent: float) -> None:
    with pytest.raises(ValidationError, match="percent"):
        _parse(valid_yaml, {"type": "network-loss", "percent": percent})


@pytest.mark.parametrize(
    ("rate", "bits"), [("64kbit", 64_000), ("1mbit", 1_000_000), ("10gbit", 10_000_000_000)]
)
def test_rate_is_read_as_bits(valid_yaml: str, rate: str, bits: int) -> None:
    exp = _parse(valid_yaml, {"type": "network-bandwidth", "rate": rate})
    assert exp.fault.rate_bits == bits


@pytest.mark.parametrize("rate", ["1mbps", "1Mb", "1", "0mbit", "11gbit", "1kbit", "1.5mbit"])
def test_ambiguous_or_extreme_rates_are_refused(valid_yaml: str, rate: str) -> None:
    """mbps means megabytes per second to tc and megabits to most people, so it is refused."""
    with pytest.raises(ValidationError, match="rate"):
        _parse(valid_yaml, {"type": "network-bandwidth", "rate": rate})


@pytest.mark.parametrize(
    "peer",
    [
        {},
        {"labelSelector": "app=db", "cidrs": ["203.0.113.0/24"]},
        {"cidrs": []},
        {"cidrs": ["db.example.com"]},
        {"cidrs": ["203.0.113.7/24"]},
        {"cidrs": ["0.0.0.0/0"]},
        {"cidrs": ["::/0"]},
        {"cidrs": ["203.0.113.0/24", "203.0.113.0/24"]},
        {"cidrs": ["203.0.113.0/24"], "maxPods": 2},
        {"labelSelector": "app=db", "maxPods": 11},
        {"labelSelector": "app=db", "namespace": "other"},
        {"apiServer": False},
        {"apiServer": True, "cidrs": ["203.0.113.0/24"]},
        {"apiServer": True, "labelSelector": "app=db"},
        {"apiServer": True, "maxPods": 2},
    ],
)
def test_bad_peers_are_refused(valid_yaml: str, peer: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="peer"):
        _parse(valid_yaml, {"type": "network-partition", "peer": peer})


def test_a_bare_address_becomes_a_single_host_range(valid_yaml: str) -> None:
    peer = {"cidrs": ["203.0.113.7", "2001:db8::1"]}
    exp = _parse(valid_yaml, {"type": "network-partition", "peer": peer})
    assert exp.fault.peer.cidrs == ["203.0.113.7/32", "2001:db8::1/128"]


@pytest.mark.parametrize(
    ("fault", "text"),
    [
        (
            {"type": "network-latency", "latency": "200ms", "jitter": "50ms"},
            "200ms latency (jitter 50ms) on all traffic leaving the pods",
        ),
        (
            {"type": "network-loss", "percent": 30, "peer": PEER_PODS},
            "30% packet loss on traffic to and from pods matching 'app=db'",
        ),
        ({"type": "network-partition"}, "no network traffic at all"),
        (
            {"type": "network-partition", "peer": {"cidrs": ["203.0.113.0/24"]}},
            "no traffic to and from 203.0.113.0/24",
        ),
        (
            {
                "type": "network-bandwidth",
                "rate": "1mbit",
                "peer": {"cidrs": ["203.0.113.0/24"]},
            },
            "1mbit limit on traffic to 203.0.113.0/24",
        ),
        (
            {"type": "network-partition", "peer": {"apiServer": True}},
            "no traffic to and from the Kubernetes API server",
        ),
        (
            {"type": "network-latency", "latency": "2s", "peer": {"apiServer": True}},
            "2s latency on traffic to the Kubernetes API server",
        ),
    ],
)
def test_a_summary_says_what_an_approver_is_agreeing_to(
    valid_yaml: str, fault: dict[str, Any], text: str
) -> None:
    assert _parse(valid_yaml, fault).fault.summary() == text


def test_network_faults_take_no_nodes(valid_yaml: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = {"type": "network-partition"}
    data["nodes"] = {"names": ["worker-1"]}
    with pytest.raises(ValidationError, match="nodes"):
        parse_experiment(yaml.safe_dump(data))


def test_addresses_stay_internal_in_the_run_record() -> None:
    schema = NetworkPartitionFault.model_json_schema(by_alias=True)
    assert schema["$defs"]["NetworkPeer"]["properties"]["cidrs"][KEY] == INTERNAL
