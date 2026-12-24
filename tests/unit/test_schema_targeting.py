"""The blast radius's targeting fields: percent, workloadRef, excludeLabels and budgets."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.schema import MAX_PODS_CEILING, Experiment, parse_experiment

DEMO = {"kind": "Deployment", "name": "demo"}
CORDON = {"fault": {"type": "node-cordon"}, "nodes": {"names": ["worker-1"]}}
STOP = {"fault": {"type": "control-plane-stop", "component": "kube-scheduler"}}
SCALE = {"fault": {"type": "scale-down", "workload": DEMO, "replicas": 1}}


def _exp(valid_yaml: str, radius: dict[str, Any], **changes: Any) -> Experiment:
    """The valid experiment with ``radius`` laid over its blast radius. None drops a field."""
    data = yaml.safe_load(valid_yaml)
    merged = {**data["blastRadius"], **radius}
    data["blastRadius"] = {k: v for k, v in merged.items() if v is not None}
    data.update(changes)
    return parse_experiment(yaml.safe_dump(data))


def test_defaults_are_what_they_were_and_budgets_are_respected(valid_yaml: str) -> None:
    br = _exp(valid_yaml, {"maxPods": None}).blast_radius
    assert (br.label_selector, br.max_pods) == ("app=demo", 1)
    assert (br.workload_ref, br.percent, br.exclude_labels) == (None, None, [])
    assert br.pod_disruption_budgets == "respect"


def test_a_workload_can_stand_in_for_the_selector(valid_yaml: str) -> None:
    br = _exp(valid_yaml, {"labelSelector": None, "workloadRef": DEMO}).blast_radius
    assert br.label_selector is None
    assert br.workload_ref is not None
    assert br.workload_ref.ref == "deployment/demo"


@pytest.mark.parametrize("radius", [{"labelSelector": None}, {"workloadRef": DEMO}])
def test_exactly_one_of_selector_and_workload(valid_yaml: str, radius: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="exactly one of labelSelector or workloadRef"):
        _exp(valid_yaml, radius)


def test_percent_alone_is_capped_only_by_the_ceiling(valid_yaml: str) -> None:
    br = _exp(valid_yaml, {"percent": 50, "maxPods": None}).blast_radius
    assert (br.percent, br.max_pods) == (50, MAX_PODS_CEILING)
    assert _exp(valid_yaml, {"percent": 50, "maxPods": 3}).blast_radius.max_pods == 3


@pytest.mark.parametrize("percent", [0, 101, 12.5, "50%"])
def test_percent_is_a_whole_number_from_1_to_100(valid_yaml: str, percent: object) -> None:
    with pytest.raises(ValidationError, match="percent"):
        _exp(valid_yaml, {"percent": percent})


@pytest.mark.parametrize("extra", [CORDON, STOP, SCALE])
def test_percent_is_only_for_faults_that_pick_pods(valid_yaml: str, extra: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="percent applies only to faults that pick pods"):
        _exp(valid_yaml, {"percent": 50}, **extra)


@pytest.mark.parametrize(
    "label", ["canary", "tier=canary", "example.com/chaos=never", "example.com/keep", "tier="]
)
def test_exclusion_labels(valid_yaml: str, label: str) -> None:
    assert _exp(valid_yaml, {"excludeLabels": [label]}).blast_radius.exclude_labels == [label]


@pytest.mark.parametrize(
    "label", ["", "a=b=c", "a!=b", "!a", "a in (b)", "a,b", "-a", "a=-b", "a" * 64, "/a", "a: b"]
)
def test_malformed_exclusion_labels(valid_yaml: str, label: str) -> None:
    with pytest.raises(ValidationError, match="excludeLabels"):
        _exp(valid_yaml, {"excludeLabels": [label]})


def test_exclusion_labels_are_unique(valid_yaml: str) -> None:
    with pytest.raises(ValidationError, match="unique"):
        _exp(valid_yaml, {"excludeLabels": ["a", "a"]})


@pytest.mark.parametrize("extra", [CORDON, STOP])
@pytest.mark.parametrize(
    "radius", [{"excludeLabels": ["canary"]}, {"podDisruptionBudgets": "ignore"}]
)
def test_node_faults_cannot_promise_to_spare_pods(
    valid_yaml: str, extra: dict[str, Any], radius: dict[str, Any]
) -> None:
    """They hit whatever runs on the node, so accepting either field would mislead."""
    with pytest.raises(ValidationError, match="Tremor does not pick its pods"):
        _exp(valid_yaml, radius, **extra)


def test_a_node_fault_may_watch_a_workload(valid_yaml: str) -> None:
    exp = _exp(valid_yaml, {"labelSelector": None, "workloadRef": DEMO}, **CORDON)
    assert exp.blast_radius.workload_ref is not None


def test_a_workload_faults_blast_radius_is_its_own_workload(valid_yaml: str) -> None:
    own = {"labelSelector": None, "workloadRef": DEMO}
    assert _exp(valid_yaml, own, **SCALE).blast_radius.workload_ref is not None
    other = {"labelSelector": None, "workloadRef": {"kind": "Deployment", "name": "other"}}
    with pytest.raises(ValidationError, match="must be the workload the fault acts on"):
        _exp(valid_yaml, other, **SCALE)


@pytest.mark.parametrize(
    ("radius", "text"),
    [
        ({}, "matching 'app=demo'"),
        ({"labelSelector": None, "workloadRef": DEMO}, "of deployment/demo"),
        (
            {"excludeLabels": ["canary", "tier=db"]},
            "matching 'app=demo' and not labelled canary or tier=db",
        ),
    ],
)
def test_the_pods_in_words(valid_yaml: str, radius: dict[str, Any], text: str) -> None:
    assert _exp(valid_yaml, radius).blast_radius.pods_text() == text


@pytest.mark.parametrize(
    ("radius", "text"),
    [
        ({}, "up to 1 pod(s) matching 'app=demo'"),
        ({"percent": 50, "maxPods": 4}, "50% of the pods matching 'app=demo' (at most 4)"),
        (
            {"podDisruptionBudgets": "ignore"},
            "up to 1 pod(s) matching 'app=demo', ignoring PodDisruptionBudgets",
        ),
    ],
)
def test_the_blast_radius_in_words(valid_yaml: str, radius: dict[str, Any], text: str) -> None:
    assert _exp(valid_yaml, radius).blast_radius.text() == text


# --- optInLabel -----------------------------------------------------------------------


def test_the_opt_in_label_narrows_either_way_of_finding_pods(valid_yaml: str) -> None:
    br = _exp(valid_yaml, {"optInLabel": "example.com/chaos=allowed"}).blast_radius
    assert br.pods_text() == "matching 'app=demo' and labelled example.com/chaos=allowed"
    by_workload = {"labelSelector": None, "workloadRef": DEMO, "optInLabel": "chaos"}
    br = _exp(valid_yaml, {**by_workload, "excludeLabels": ["canary"]}).blast_radius
    assert br.pods_text() == "of deployment/demo and labelled chaos and not labelled canary"


@pytest.mark.parametrize("label", ["", "a b", "a,b", "a in (b)", "!a", "=x", "a!=b"])
def test_malformed_opt_in_labels(valid_yaml: str, label: str) -> None:
    with pytest.raises(ValidationError, match="optInLabel"):
        _exp(valid_yaml, {"optInLabel": label})


@pytest.mark.parametrize("extra", [CORDON, STOP, SCALE])
def test_only_faults_that_pick_pods_can_honour_an_opt_in(
    valid_yaml: str, extra: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError, match="optInLabel applies only to faults that pick pods"):
        _exp(valid_yaml, {"optInLabel": "chaos"}, **extra)
