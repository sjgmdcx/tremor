"""An attack step's blast radius is its decoy namespace, and nothing selects pods."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from tremor.apigroup import api_group
from tremor.schema import parse_experiment

ATTACK = """
apiVersion: {group}/v1alpha1
kind: Experiment
metadata:
  name: attack-list-secrets
  namespace: tremor-system
spec:
  description: Try to list secrets in the decoy namespace.
  hypothesis: The decoy account is refused.
  steadyState:
    probes: []
  fault:
    type: attack-step
    step: list-secrets
  blastRadius:
    namespace: tremor-attack-range
{radius}
  duration: 1m
"""

POD_FAULT = """
apiVersion: {group}/v1alpha1
kind: Experiment
metadata:
  name: pods
  namespace: tremor-system
spec:
  description: Delete one pod.
  hypothesis: The pod comes back.
  steadyState:
    probes: []
  fault:
    type: pod-delete
  blastRadius:
    namespace: shop
    labelSelector: app=demo
  duration: 1m
"""


def _attack(radius: str) -> str:
    return ATTACK.replace("{radius}", radius).replace("{group}", api_group())


def test_an_attack_step_needs_no_pod_selector() -> None:
    exp = parse_experiment(_attack(""))
    assert exp.blast_radius.namespace == "tremor-attack-range"
    assert exp.blast_radius.label_selector is None
    assert exp.blast_radius.workload_ref is None


@pytest.mark.parametrize(
    "radius",
    [
        "    labelSelector: app=demo",
        "    workloadRef:\n      kind: Deployment\n      name: podinfo",
    ],
    ids=["label-selector", "workload-ref"],
)
def test_an_attack_step_refuses_a_pod_selector(radius: str) -> None:
    with pytest.raises(ValidationError, match="attack-step"):
        parse_experiment(_attack(radius))


def test_other_faults_still_need_a_way_to_find_pods() -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        parse_experiment(
            POD_FAULT.replace("    labelSelector: app=demo\n", "").replace("{group}", api_group())
        )
