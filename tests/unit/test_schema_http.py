"""HTTP faults in the experiment schema: delayed and aborted requests."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.schema import (
    HTTP_FAULT_TYPES,
    IN_POD_FAULT_TYPES,
    NETWORK_FAULT_TYPES,
    POD_FAULT_TYPES,
    HttpAbortFault,
    HttpDelayFault,
    is_http_fault,
    parse_experiment,
    takes_pods_down,
)

DELAY = {"type": "http-delay", "delay": "2s", "percent": 50, "service": "checkout"}
ABORT = {"type": "http-abort", "status": 503, "percent": 12.5, "service": "checkout"}
ROUTE = {"kind": "HTTPRoute", "name": "checkout"}


def _parse(valid_yaml: str, fault: dict[str, Any], **radius: Any) -> Any:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data["blastRadius"].update(radius)
    return parse_experiment(yaml.safe_dump(data))


def _without(fault: dict[str, Any], *names: str) -> dict[str, Any]:
    return {k: v for k, v in fault.items() if k not in names}


@pytest.mark.parametrize(("fault", "model"), [(DELAY, HttpDelayFault), (ABORT, HttpAbortFault)])
def test_each_http_fault_parses(valid_yaml: str, fault: dict[str, Any], model: type) -> None:
    exp = _parse(valid_yaml, fault)
    assert exp.fault.type in HTTP_FAULT_TYPES
    assert is_http_fault(exp)
    assert not takes_pods_down(exp.fault)
    assert isinstance(exp.fault, model)


def test_http_faults_are_not_packet_faults() -> None:
    """A proxy that holds back requests is no stand-in for delayed packets."""
    assert not HTTP_FAULT_TYPES & (NETWORK_FAULT_TYPES | IN_POD_FAULT_TYPES | POD_FAULT_TYPES)


@pytest.mark.parametrize("delay", ["0ms", "31s", "2", 2, "1.5s", "2m", "-1s"])
def test_a_bad_delay_is_refused(valid_yaml: str, delay: object) -> None:
    with pytest.raises(ValidationError):
        _parse(valid_yaml, {**DELAY, "delay": delay})


@pytest.mark.parametrize("status", [200, 302, 399, 600, "teapot"])
def test_only_error_statuses_abort_a_request(valid_yaml: str, status: object) -> None:
    with pytest.raises(ValidationError):
        _parse(valid_yaml, {**ABORT, "status": status})


@pytest.mark.parametrize("percent", [0, 0.05, 100.1, -1])
@pytest.mark.parametrize("fault", [DELAY, ABORT])
def test_percent_is_a_share_of_requests(
    valid_yaml: str, fault: dict[str, Any], percent: float
) -> None:
    with pytest.raises(ValidationError):
        _parse(valid_yaml, {**fault, "percent": percent})


@pytest.mark.parametrize("fault", [DELAY, ABORT])
def test_percent_has_no_default(valid_yaml: str, fault: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="percent"):
        _parse(valid_yaml, _without(fault, "percent"))


@pytest.mark.parametrize(
    "fault", [_without(DELAY, "service"), {**DELAY, "route": ROUTE}], ids=["neither", "both"]
)
def test_it_needs_one_thing_to_hit(valid_yaml: str, fault: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="exactly one of service or route"):
        _parse(valid_yaml, fault)


@pytest.mark.parametrize(
    ("target", "ref"),
    [
        ({"service": "checkout"}, "service/checkout"),
        ({"route": ROUTE}, "httproute/checkout"),
        ({"route": {"kind": "GRPCRoute", "name": "pay"}}, "grpcroute/pay"),
    ],
)
def test_the_target_is_written_as_kubectl_does(
    valid_yaml: str, target: dict[str, Any], ref: str
) -> None:
    fault = _parse(valid_yaml, {**_without(DELAY, "service"), **target}).fault
    assert fault.ref == ref
    assert fault.summary() == f"2s delay on 50% of requests to {ref}"


def test_an_abort_says_which_status(valid_yaml: str) -> None:
    fault = _parse(valid_yaml, ABORT).fault
    assert (
        fault.summary() == "HTTP 503 instead of an answer to 12.5% of requests to service/checkout"
    )


@pytest.mark.parametrize(
    "radius",
    [{"percent": 50}, {"excludeLabels": ["a=b"]}, {"podDisruptionBudgets": "ignore"}],
)
def test_settings_that_pick_pods_are_refused(valid_yaml: str, radius: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match=next(iter(radius))):
        _parse(valid_yaml, DELAY, **radius)


def test_changing_routing_someone_else_owns_has_to_be_asked_for(valid_yaml: str) -> None:
    assert _parse(valid_yaml, DELAY).fault.patch_existing is None
    fault = _parse(valid_yaml, {**DELAY, "patchExisting": True}).fault
    assert "may change routing Tremor did not create" in fault.summary()
    with pytest.raises(ValidationError, match="patchExisting"):
        _parse(valid_yaml, {**_without(DELAY, "service"), "route": ROUTE, "patchExisting": True})
