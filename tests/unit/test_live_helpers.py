"""The live suites' own guards and helpers, checked against fakes.

These decide where a live run may act, so they are tested without a cloud account.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from types import SimpleNamespace
from typing import Any

import pytest

from tests.live import aws, clusters
from tests.live.gate import LiveConfigError
from tremor.apigroup import api_group

from .node_fakes import FakeNodeCoreApi, make_node

# --- which platform is this ------------------------------------------------------------


@pytest.mark.parametrize(
    ("version", "groups", "labels", "expected"),
    [
        ("v1.36.2-eks-3abbec1", [], {}, "eks"),
        ("v1.36.1-gke.1500000", [], {}, "gke"),
        ("v1.36.0", [], {"kubernetes.azure.com/cluster": "MC_x"}, "aks"),
        ("v1.36.0", ["config.openshift.io"], {}, "openshift"),
        # OpenShift on a cloud is still OpenShift: its admission rules are what differ.
        ("v1.36.0-eks-1", ["config.openshift.io"], {}, "openshift"),
        ("v1.37.0", ["apps"], {}, None),
    ],
)
def test_platform_is_read_from_the_cluster(
    version: str, groups: list[str], labels: dict[str, str], expected: str | None
) -> None:
    assert clusters.detect_platform(version, groups, [labels]) == expected


def test_a_context_on_another_platform_is_refused() -> None:
    with pytest.raises(LiveConfigError, match="eks"):
        clusters.require_platform("eks", "gke", "some-context")
    with pytest.raises(LiveConfigError, match="eks"):
        clusters.require_platform("eks", None, "some-context")
    clusters.require_platform("eks", "eks", "some-context")


# --- which node may be touched ----------------------------------------------------------


def _labelled(name: str, **labels: str) -> Any:
    node = make_node(name)
    node.metadata.labels = {**(node.metadata.labels or {}), **labels}
    return node


def test_only_a_node_labelled_for_chaos_may_be_touched() -> None:
    allowed = _labelled("yes", **{f"{api_group()}/chaos": "allowed"})
    api = FakeNodeCoreApi(nodes=[allowed, make_node("no")])

    clusters.require_allowed_node(api, "yes")
    with pytest.raises(LiveConfigError, match="not labelled"):
        clusters.require_allowed_node(api, "no")


def test_every_namespace_but_the_suites_own_is_protected() -> None:
    names = ["default", "openshift-monitoring", "tremor-live-abc", "kube-system"]
    api = SimpleNamespace(
        list_namespace=lambda **_: SimpleNamespace(
            items=[SimpleNamespace(metadata=SimpleNamespace(name=n)) for n in names]
        )
    )

    protected = clusters.other_namespaces(api, "tremor-live-abc")

    assert set(names) - set(protected) == {"tremor-live-abc"}


def test_node_load_is_read_from_the_kubelet_summary() -> None:
    summary = {"node": {"cpu": {"usageNanoCores": 250000000}, "memory": {"workingSetBytes": 1024}}}

    assert clusters.parse_load(json.dumps(summary)) == clusters.NodeLoad(cores=0.25, memory=1024)


# --- which AWS resources may be touched -------------------------------------------------


def _instance(state: str = "running", **tags: str) -> dict[str, Any]:
    return {
        "InstanceId": "i-0123456789abcdef0",
        "State": {"Name": state},
        "Placement": {"AvailabilityZone": "eu-west-1a"},
        "Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
    }


def test_only_a_running_instance_tagged_for_tests_may_be_stopped() -> None:
    aws.require_test_instance(_instance(**{aws.TEST_TAG: aws.TEST_TAG_VALUE}))

    with pytest.raises(LiveConfigError, match=aws.TEST_TAG):
        aws.require_test_instance(_instance())
    with pytest.raises(LiveConfigError, match=aws.TEST_TAG):
        aws.require_test_instance(_instance(**{aws.TEST_TAG: "production"}))
    with pytest.raises(LiveConfigError, match="stopped"):
        aws.require_test_instance(_instance("stopped", **{aws.TEST_TAG: aws.TEST_TAG_VALUE}))


def _template(**changes: Any) -> dict[str, Any]:
    template: dict[str, Any] = {
        "targets": {
            "TestInstances": {
                "resourceType": "aws:ec2:instance",
                "resourceTags": {aws.TEST_TAG: aws.TEST_TAG_VALUE},
            }
        },
        "actions": {
            "StopInstances": {
                "actionId": "aws:ec2:stop-instances",
                "parameters": {"startInstancesAfterDuration": "PT5M"},
            }
        },
    }
    return {**template, **changes}


def test_the_fis_template_from_the_test_infrastructure_is_accepted() -> None:
    aws.require_test_template(_template())


@pytest.mark.parametrize(
    "template",
    [
        _template(actions={"x": {"actionId": "aws:ec2:terminate-instances"}}),
        _template(actions={"x": {"actionId": "aws:ec2:stop-instances", "parameters": {}}}),
        _template(actions={}),
        _template(targets={}),
        _template(targets={"All": {"resourceType": "aws:ec2:instance", "resourceTags": {}}}),
        _template(
            targets={
                "ByArn": {
                    "resourceType": "aws:ec2:instance",
                    "resourceArns": ["arn:aws:ec2:eu-west-1:123456789012:instance/i-1"],
                }
            }
        ),
    ],
)
def test_any_other_fis_template_is_refused(template: dict[str, Any]) -> None:
    with pytest.raises(LiveConfigError):
        aws.require_test_template(template)


class FakeSqs:
    def __init__(self, bodies: list[dict[str, Any]]) -> None:
        self.batches = [
            [{"Body": json.dumps(b), "ReceiptHandle": str(i)}] for i, b in enumerate(bodies)
        ]
        self.deleted: list[str] = []

    def receive_message(self, **_: Any) -> dict[str, Any]:
        return {"Messages": self.batches.pop(0)} if self.batches else {}

    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> None:
        self.deleted.append(ReceiptHandle)


def _fis_event(experiment: str, status: str) -> dict[str, Any]:
    return {
        "source": "aws.fis",
        "detail-type": "FIS Experiment State Change",
        "detail": {"experiment-id": experiment, "new-state": {"status": status}},
    }


def test_the_running_event_for_this_experiment_is_picked_from_the_queue() -> None:
    wanted = _fis_event("EXP1", "running")
    sqs = FakeSqs([_fis_event("EXP0", "running"), _fis_event("EXP1", "initiating"), wanted])

    assert aws.wait_for_event(sqs, "url", "EXP1", "running", timeout=60) == wanted
    # Another run's event is left for whoever is waiting for it.
    assert sqs.deleted == ["1", "2"]


def test_a_missing_event_shows_what_did_arrive() -> None:
    now = iter(range(0, 1000, 30))
    odd = {"source": "aws.fis", "detail": {"experiment-id": "EXP1", "surprise": True}}

    with pytest.raises(TimeoutError, match="surprise"):
        aws.wait_for_event(
            FakeSqs([odd]), "url", "EXP1", "running", timeout=60, clock=lambda: float(next(now))
        )


def test_the_failing_service_answers_once_then_fails() -> None:
    with aws.failing_after_first_request() as url:
        with urllib.request.urlopen(url) as first:  # noqa: S310 (local test server)
            assert first.status == 200
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(url)  # noqa: S310 (local test server)
        assert caught.value.code == 503
