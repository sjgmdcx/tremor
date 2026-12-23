"""The range block of a Prometheus probe."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.schema import PrometheusProbe, parse_experiment


def _probe(valid_yaml: str, block: dict[str, Any]) -> PrometheusProbe:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"]["probes"][1]["range"] = block
    probe = parse_experiment(yaml.safe_dump(data)).steady_state.probes[1]
    assert isinstance(probe, PrometheusProbe)
    return probe


def test_a_window_is_enough(valid_yaml: str) -> None:
    window = _probe(valid_yaml, {"window": "5m"}).range
    assert window is not None
    assert (window.window_seconds, window.step_seconds, window.reduce) == (300, 15, "worst")
    assert window.samples == 21


def test_without_a_range_the_query_is_instant(valid_yaml: str) -> None:
    assert parse_experiment(valid_yaml).steady_state.probes[1].range is None  # type: ignore[union-attr]


def test_the_record_uses_the_names_of_the_file(valid_yaml: str) -> None:
    probe = _probe(valid_yaml, {"window": "5m", "step": "30s", "reduce": "average"})
    dumped = probe.model_dump(mode="json", by_alias=True)["range"]
    assert dumped == {"window": 300, "step": 30, "reduce": "average"}
    assert PrometheusProbe.model_validate(probe.model_dump(by_alias=True)) == probe


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ({}, "window"),
        ({"window": "2h"}, "3600"),
        ({"window": "10s", "step": "15s"}, "step must not be longer than window"),
        ({"window": "1h", "step": "1s"}, "at most 1000 samples"),
        ({"window": "5m", "reduce": "median"}, "reduce"),
    ],
)
def test_a_bad_range_is_refused(valid_yaml: str, block: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _probe(valid_yaml, block)
