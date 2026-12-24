"""An experiment and its fault in words, the same for the pages and the PDF."""

from __future__ import annotations

from typing import Any

import pytest
import yaml

from tremor.console.describe import as_yaml, deliveries, effect, limit, plan, schedule, selector
from tremor.platforms import PlatformDelivery
from tremor.sink import SinkDelivery

from .console_records import experiment, record, result

WORKLOAD = {"kind": "Deployment", "name": "web"}
NODES = {"nodes": {"names": ["n1"]}}


def _experiment(**changes: Any) -> dict[str, Any]:
    found: dict[str, Any] = record(result(experiment=experiment(**changes)))["experiment"]
    return found


@pytest.mark.parametrize(
    ("changes", "says", "does"),
    [
        ({}, None, "Deletes up to 1 pod matching app=web in namespace shop"),
        (
            {"fault": {"type": "network-latency", "latency": "200ms"}},
            "200ms latency on all traffic leaving the pods",
            "200ms latency on all traffic leaving the pods, "
            "for up to 1 pod matching app=web in namespace shop",
        ),
        (
            {"fault": {"type": "scale-down", "workload": WORKLOAD, "replicas": 0}},
            "deployment/web down to 0 replicas",
            "Scales deployment/web in namespace shop down to 0 replicas",
        ),
        (
            {"fault": {"type": "rollout-restart", "workload": WORKLOAD}},
            "every pod of deployment/web",
            "Restarts every pod of deployment/web in namespace shop",
        ),
        (
            {"fault": {"type": "container-kill", "container": "web"}},
            "SIGKILL to container 'web'",
            "SIGKILL to container 'web', for up to 1 pod matching app=web in namespace shop",
        ),
        (
            {
                "fault": {
                    "type": "pod-stress",
                    "stressor": "memory",
                    "workers": 1,
                    "size": "256MiB",
                    "container": "web",
                }
            },
            "256MiB of memory held in container 'web'",
            "256MiB of memory held in container 'web', "
            "for up to 1 pod matching app=web in namespace shop",
        ),
        (
            {
                "fault": {
                    "type": "http-abort",
                    "status": 503,
                    "percent": 50,
                    "service": "web",
                }
            },
            "HTTP 503 instead of an answer to 50% of requests to service/web",
            "HTTP 503 instead of an answer to 50% of requests to service/web in namespace shop",
        ),
        ({"fault": {"type": "node-drain"}, **NODES}, None, "Drains n1"),
        (
            {
                "fault": {"type": "host-stress", "stressor": "cpu", "workers": 2, "load": 80},
                **NODES,
            },
            "80% load on 2 CPU workers",
            "80% load on 2 CPU workers, on n1",
        ),
        (
            {
                "fault": {
                    "type": "host-stress",
                    "stressor": "memory",
                    "workers": 1,
                    "size": "256MiB",
                },
                **NODES,
            },
            "256MiB of memory held",
            "256MiB of memory held, on n1",
        ),
        (
            {
                "fault": {"type": "runtime-outage", "runtime": "containerd", "mode": "freeze"},
                **NODES,
            },
            "containerd frozen",
            "Freezes containerd on n1",
        ),
        (
            {"fault": {"type": "control-plane-stop", "component": "kube-scheduler"}},
            "kube-scheduler stopped",
            "Stops kube-scheduler",
        ),
    ],
)
def test_each_fault_in_words(changes: dict[str, Any], says: str | None, does: str) -> None:
    found = _experiment(**changes)
    assert effect(found) == says
    assert plan(found)["head"] == does + "."


def test_a_fault_this_console_does_not_know_is_named_and_not_guessed_at() -> None:
    found = _experiment()
    found["fault"] = {"type": "solar-flare", "size": "large"}
    assert effect(found) is None
    assert plan(found)["head"].startswith("solar-flare on up to 1 pod")


def test_the_plan_says_how_long_and_what_stops_it() -> None:
    lines = plan(_experiment(restore={"timeoutSeconds": 90}))["lines"]
    assert lines == [
        "Holds the fault for 20s, checking probes every 2s.",
        "Aborts if web fails 3 checks in a row.",
        "Waits up to 90s for the blast radius to be restored.",
    ]


def test_the_limit_counts_the_peers_of_a_network_fault() -> None:
    peer = {"labelSelector": "app=db", "maxPods": 2}
    found = _experiment(fault={"type": "network-partition", "peer": peer})
    assert limit(found) == "at most 1 pod, and at most 2 peer pods matching app=db"
    assert limit(_experiment(fault={"type": "node-cordon"}, **NODES)) == "node n1"


def test_a_schedule_in_words() -> None:
    assert schedule(_experiment()) is None
    block = {"cron": "0 10 * * tue", "timeZone": "Europe/Dublin", "until": "2027-03-31"}
    assert schedule(_experiment(schedule=block)) == "0 10 * * tue, Europe/Dublin, until 2027-03-31"
    times: dict[str, Any] = {
        "cron": None,
        "random": {"days": ["mon"], "start": "10:00", "end": "16:00", "oneDayIn": 1},
        "timeZone": "UTC",
    }
    radius = {"namespace": "shop", "labelSelector": "app=web", "optInLabel": "chaos"}
    assert (
        schedule(_experiment(schedule=times, blastRadius=radius))
        == "once a day at a random time from 10:00 to 16:00 on mon, UTC"
    )


def test_pods_that_have_to_opt_in_are_named() -> None:
    radius = {"namespace": "shop", "labelSelector": "app=web", "optInLabel": "chaos=allowed"}
    found = _experiment(blastRadius=radius)
    assert selector(found) == "app=web, if labelled chaos=allowed"
    assert plan(found)["head"] == (
        "Deletes up to 1 pod matching app=web and labelled chaos=allowed in namespace shop."
    )


def test_where_the_result_was_sent_and_whether_it_got_there() -> None:
    data = record(
        result(
            sink=SinkDelivery(format="cloudevents", attempts=3, delivered=False, http_status=503),
            platform_sinks=[
                PlatformDelivery(
                    platform="incident_io",
                    kind="alert",
                    action="firing",
                    attempts=1,
                    delivered=True,
                    http_status=202,
                )
            ],
        )
    )
    assert deliveries(data) == [
        {
            "to": "Webhook",
            "what": "CloudEvents",
            "delivered": False,
            "text": "Not delivered after 3 attempts, HTTP 503",
        },
        {"to": "incident.io", "what": "alert, firing", "delivered": True, "text": "Delivered"},
    ]
    assert deliveries(record(result())) == []


def test_the_experiment_as_yaml_leaves_out_what_was_never_set() -> None:
    text = as_yaml(_experiment())
    assert "null" not in text
    assert yaml.safe_load(text)["blastRadius"]["labelSelector"] == "app=web"


@pytest.mark.parametrize(
    ("radius", "head", "most", "short"),
    [
        (
            {"workloadRef": WORKLOAD, "maxPods": 2},
            "Deletes up to 2 pods of deployment/web in namespace shop.",
            "at most 2 pods",
            "deployment/web",
        ),
        (
            {"labelSelector": "app=web", "percent": 50, "excludeLabels": ["keep", "tier=db"]},
            "Deletes 50% of the pods (at most 10) matching app=web, except those labelled keep or "
            "tier=db, in namespace shop.",
            "50% of the pods, at most 10 pods",
            "app=web, except keep or tier=db",
        ),
    ],
)
def test_richer_targeting(radius: dict[str, Any], head: str, most: str, short: str) -> None:
    found = _experiment(blastRadius={"namespace": "shop", **radius})
    assert plan(found)["head"] == head
    assert limit(found) == most
    assert selector(found) == short


def test_a_run_that_may_break_a_budget_says_so() -> None:
    radius = {"namespace": "shop", "labelSelector": "app=web", "podDisruptionBudgets": "ignore"}
    says = "Ignores PodDisruptionBudgets."
    assert says in plan(_experiment(blastRadius=radius))["lines"]
    assert says not in plan(_experiment())["lines"]


def test_the_limit_of_an_http_fault_is_its_share_of_requests() -> None:
    fault = {"type": "http-delay", "delay": "2s", "percent": 12.5, "service": "web"}
    assert limit(_experiment(fault=fault)) == "12.5% of requests to service/web"
