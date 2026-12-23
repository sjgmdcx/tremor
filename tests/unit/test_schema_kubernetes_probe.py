"""The kubernetes probe type: what each check needs, and what it refuses."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.schema import Experiment, KubernetesProbe, parse_experiment, uses_kubernetes_probes

REPLICAS = {
    "name": "enough-replicas",
    "type": "kubernetes",
    "check": "available-replicas",
    "workload": {"kind": "Deployment", "name": "demo"},
    "comparator": ">=",
    "threshold": 2,
}
BUDGET = {
    "name": "budget-left",
    "type": "kubernetes",
    "check": "disruptions-allowed",
    "podDisruptionBudget": "demo",
    "comparator": ">=",
    "threshold": 1,
}
RESTARTS = {
    "name": "no-restarts",
    "type": "kubernetes",
    "check": "restart-count",
    "comparator": "<=",
    "threshold": 0,
}


def _parse(valid_yaml: str, *probes: dict[str, Any]) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"] = {"probes": list(probes)}
    data["abortConditions"] = []
    return parse_experiment(yaml.safe_dump(data))


def test_each_check_loads_without_an_allowed_host(valid_yaml: str) -> None:
    probes = _parse(valid_yaml, REPLICAS, BUDGET, RESTARTS).steady_state.probes
    assert all(isinstance(p, KubernetesProbe) for p in probes)
    assert [p.summary() for p in probes if isinstance(p, KubernetesProbe)] == [
        "available replicas of deployment/demo >= 2",
        "disruptions allowed by poddisruptionbudget/demo >= 1",
        "container restarts since the run began <= 0",
    ]


def test_the_namespace_is_named_when_it_is_not_the_blast_radius(valid_yaml: str) -> None:
    (probe,) = _parse(valid_yaml, {**REPLICAS, "namespace": "payments"}).steady_state.probes
    assert isinstance(probe, KubernetesProbe)
    assert probe.summary() == "available replicas of deployment/demo in namespace payments >= 2"


def test_restarts_may_be_counted_in_other_pods(valid_yaml: str) -> None:
    downstream = {**RESTARTS, "namespace": "payments", "labelSelector": "app=ledger"}
    (probe,) = _parse(valid_yaml, downstream).steady_state.probes
    assert isinstance(probe, KubernetesProbe)
    assert "app=ledger" in probe.summary()


@pytest.mark.parametrize(
    ("probe", "message"),
    [
        ({**REPLICAS, "workload": None}, "needs workload"),
        ({**BUDGET, "podDisruptionBudget": None}, "needs podDisruptionBudget"),
        ({**REPLICAS, "podDisruptionBudget": "demo"}, "podDisruptionBudget applies only to"),
        ({**BUDGET, "labelSelector": "app=demo"}, "labelSelector applies only to"),
        ({**RESTARTS, "workload": REPLICAS["workload"]}, "workload applies only to"),
        ({**RESTARTS, "namespace": "payments"}, "needs labelSelector"),
        ({**REPLICAS, "threshold": -1}, "greater than or equal to 0"),
        ({**REPLICAS, "threshold": 1.5}, "integer"),
        ({**REPLICAS, "check": "pod-count"}, "check"),
        ({**REPLICAS, "url": "http://x/"}, "url"),
    ],
)
def test_a_check_with_the_wrong_fields_is_refused(
    valid_yaml: str, probe: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        _parse(valid_yaml, {k: v for k, v in probe.items() if v is not None})


def test_an_abort_condition_can_name_one(valid_yaml: str) -> None:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"] = {"probes": [REPLICAS]}
    data["abortConditions"] = [{"probe": "enough-replicas", "consecutiveFailures": 2}]
    assert uses_kubernetes_probes(parse_experiment(yaml.safe_dump(data)))


def test_url_probes_alone_need_no_cluster(valid_yaml: str) -> None:
    assert not uses_kubernetes_probes(parse_experiment(valid_yaml))
