"""TCP faults in the experiment schema: connections through a proxy in the path."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.schema import (
    HTTP_FAULT_TYPES,
    NETWORK_FAULT_TYPES,
    POD_FAULT_TYPES,
    TCP_FAULT_TYPES,
    TcpBandwidthFault,
    TcpFault,
    TcpLatencyFault,
    TcpResetFault,
    TcpTimeoutFault,
    is_traffic_fault,
    parse_experiment,
    takes_pods_down,
)

PROXY = {"service": "toxiproxy", "name": "redis"}
LATENCY = {"type": "tcp-latency", "latency": "300ms", "percent": 100, "proxy": PROXY}
BANDWIDTH = {"type": "tcp-bandwidth", "rate": "80kbit", "percent": 100, "proxy": PROXY}
TIMEOUT = {"type": "tcp-timeout", "percent": 25, "proxy": PROXY}
RESET = {"type": "tcp-reset", "percent": 5, "proxy": PROXY}


def _parse(valid_yaml: str, fault: dict[str, Any], **radius: Any) -> Any:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data["blastRadius"].update(radius)
    return parse_experiment(yaml.safe_dump(data))


@pytest.mark.parametrize(
    ("fault", "model", "summary"),
    [
        (
            LATENCY,
            TcpLatencyFault,
            "300ms latency on 100% of connections through toxiproxy/redis, downstream",
        ),
        (
            {**LATENCY, "jitter": "50ms", "direction": "upstream"},
            TcpLatencyFault,
            "300ms latency (jitter 50ms) on 100% of connections through toxiproxy/redis, upstream",
        ),
        (
            BANDWIDTH,
            TcpBandwidthFault,
            "80kbit limit on 100% of connections through toxiproxy/redis, downstream",
        ),
        (
            TIMEOUT,
            TcpTimeoutFault,
            "no data on 25% of connections through toxiproxy/redis, downstream",
        ),
        (
            {**TIMEOUT, "after": "5s"},
            TcpTimeoutFault,
            "no data, then closed after 5s, on 25% of connections through toxiproxy/redis, "
            "downstream",
        ),
        (
            RESET,
            TcpResetFault,
            "reset of 5% of connections through toxiproxy/redis, downstream",
        ),
        (
            {**RESET, "after": "500ms"},
            TcpResetFault,
            "reset after 500ms of 5% of connections through toxiproxy/redis, downstream",
        ),
    ],
)
def test_each_tcp_fault_parses_and_says_what_it_does(
    valid_yaml: str, fault: dict[str, Any], model: type, summary: str
) -> None:
    exp = _parse(valid_yaml, fault)
    assert exp.fault.type in TCP_FAULT_TYPES
    assert is_traffic_fault(exp)
    assert not takes_pods_down(exp.fault)
    assert isinstance(exp.fault, TcpFault)
    assert isinstance(exp.fault, model)
    assert exp.fault.summary() == summary
    assert exp.fault.proxy.api_port == 8474


def test_tcp_faults_are_a_layer_of_their_own() -> None:
    """A proxy that slows a connection is no stand-in for slow packets or slow requests."""
    assert len(TCP_FAULT_TYPES) == 4
    assert not TCP_FAULT_TYPES & (NETWORK_FAULT_TYPES | HTTP_FAULT_TYPES | POD_FAULT_TYPES)


@pytest.mark.parametrize(
    "change",
    [
        {"latency": "0ms"},
        {"latency": "31s"},
        {"latency": "300"},
        {"jitter": "301ms"},
        {"percent": 0},
        {"percent": 101},
        {"direction": "both"},
        {"proxy": None},
        {"proxy": {"service": "toxiproxy"}},
        {"proxy": {"name": "redis"}},
        {"proxy": {**PROXY, "apiPort": 0}},
        # These would change the path of the call to the proxy's API.
        {"proxy": {**PROXY, "name": "../reset"}},
        {"proxy": {**PROXY, "name": ".."}},
        {"proxy": {**PROXY, "name": "a/b"}},
        {"proxy": {**PROXY, "name": "a?b"}},
    ],
)
def test_bad_settings_are_refused(valid_yaml: str, change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _parse(valid_yaml, {**LATENCY, **change})


def test_the_share_of_connections_has_to_be_said(valid_yaml: str) -> None:
    with pytest.raises(ValidationError, match="percent"):
        _parse(valid_yaml, {k: v for k, v in LATENCY.items() if k != "percent"})


@pytest.mark.parametrize("rate", ["1mbps", "0kbit", "11gbit", "fast"])
def test_a_bad_rate_is_refused(valid_yaml: str, rate: str) -> None:
    with pytest.raises(ValidationError):
        _parse(valid_yaml, {**BANDWIDTH, "rate": rate})


@pytest.mark.parametrize(
    ("fault", "after"), [(TIMEOUT, "0s"), (TIMEOUT, "301s"), (RESET, "0ms"), (RESET, "6s")]
)
def test_a_bad_wait_is_refused(valid_yaml: str, fault: dict[str, Any], after: str) -> None:
    with pytest.raises(ValidationError):
        _parse(valid_yaml, {**fault, "after": after})


@pytest.mark.parametrize(
    "radius",
    [
        {"percent": 50},
        {"excludeLabels": ["keep"]},
        {"podDisruptionBudgets": "ignore"},
        {"optInLabel": "chaos=yes"},
    ],
)
def test_settings_that_pick_pods_are_refused(valid_yaml: str, radius: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _parse(valid_yaml, LATENCY, **radius)
