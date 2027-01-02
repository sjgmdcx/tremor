"""Feature 70: the firewall bypass and request handling steps run through LeWAF, not the
decoy site directly, and the firewall's objects are always cleaned up."""

from __future__ import annotations

import json
from typing import Any

from tremor.attack_executor import run_steps
from tremor.attack_guard import Probe
from tremor.decoy_firewall import (
    FIREWALL_PORT,
    FIREWALL_RULES,
    FIREWALL_RULES_CONFIGMAP,
    FIREWALL_TARGET_NAME,
    firewall_objects,
)
from tremor.decoy_web import WEB_TARGET_NAME
from tremor.web_probes import FIREWALL_STEPS

GROUP = "tremor.example.github.io"
NAMESPACE = "range"
DECOY_LABELS = {f"{GROUP}/attack-range": "decoys"}
PROBES = [Probe("this machine (SSH)", "10.0.2.2", 22, "unreachable")]
CONTROL = [Probe("this machine (SSH)", "10.0.2.2", 22, "reachable")]
IMAGE = "example.invalid/tremor-runner:test"
FIREWALL_IMAGE = "example.invalid/lewaf-proxy:test"
POD_PATH = f"/api/v1/namespaces/{NAMESPACE}/pods"
CONFIGMAP_PATH = f"/api/v1/namespaces/{NAMESPACE}/configmaps"
POLICY_PATH = f"/apis/networking.k8s.io/v1/namespaces/{NAMESPACE}/networkpolicies"
DECOY_PATH = f"{POD_PATH}/{WEB_TARGET_NAME}"
FIREWALL_PATH = f"{POD_PATH}/{FIREWALL_TARGET_NAME}"


class FakeCluster:
    """Answers the runner's requests for the decoy site, the firewall and the attacker pod."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []
        self.attacker_name = ""

    def send(self, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        self.calls.append((method, path, body))
        if method == "GET" and path == DECOY_PATH:
            return 200, json.dumps({"status": {"podIP": "10.1.2.3", "phase": "Running"}})
        if method == "POST" and path == CONFIGMAP_PATH:
            return 201, "{}"
        if method == "POST" and path == POLICY_PATH:
            return 201, "{}"
        if (
            method == "POST"
            and path == POD_PATH
            and body
            and body["metadata"]["name"] == (FIREWALL_TARGET_NAME)
        ):
            return 201, "{}"
        if method == "GET" and path == FIREWALL_PATH:
            return 200, json.dumps({"status": {"podIP": "10.5.5.5", "phase": "Running"}})
        if method == "POST" and path == POD_PATH:
            self.attacker_name = body["metadata"]["name"] if body else ""
            return 201, "{}"
        if method == "GET" and path.endswith("/log"):
            return 200, json.dumps({"method": "GET", "path": "/search", "status": 403})
        if method == "GET" and self.attacker_name and path.endswith(self.attacker_name):
            return 200, json.dumps({"status": {"phase": "Succeeded", "podIP": "10.9.9.9"}})
        if method == "DELETE":
            return 200, "{}"
        return 404, "{}"


def _run(cluster: FakeCluster, step: str, **kwargs: Any) -> Any:
    return run_steps(
        lambda *_a: (403, ""),
        NAMESPACE,
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=[step],
        runner_send=cluster.send,
        attacker_image=IMAGE,
        pause=lambda _s: None,
        **kwargs,
    )


def test_firewall_steps_are_skipped_without_a_firewall_image() -> None:
    for step in FIREWALL_STEPS:
        cluster = FakeCluster()
        result = _run(cluster, step)
        assert result.skipped == [step]
        assert not any(m == "POST" for m, _p, _b in cluster.calls)


def test_a_firewall_step_creates_the_firewall_before_the_attacker_pod() -> None:
    cluster = FakeCluster()
    result = _run(cluster, "web-firewall-bypass", firewall_image=FIREWALL_IMAGE)
    assert result.steps[0].step == "web-firewall-bypass"
    posts = [p for m, p, _b in cluster.calls if m == "POST"]
    assert posts.index(CONFIGMAP_PATH) < posts.index(POD_PATH)
    assert posts.count(POLICY_PATH) == 3  # firewall ingress, firewall egress, attacker egress
    assert posts.count(POD_PATH) == 2  # the firewall pod, then the attacker pod


def test_the_attacker_pod_targets_the_firewall_not_the_decoy_site_directly() -> None:
    cluster = FakeCluster()
    _run(cluster, "web-request-handling", firewall_image=FIREWALL_IMAGE)
    attacker_pods = [
        body
        for m, p, body in cluster.calls
        if m == "POST"
        and p == POD_PATH
        and body
        and body["metadata"]["name"] != FIREWALL_TARGET_NAME
    ]
    assert len(attacker_pods) == 1
    command = attacker_pods[0]["spec"]["containers"][0]["command"]
    assert "10.5.5.5" in command
    assert str(FIREWALL_PORT) in command
    assert "10.1.2.3" not in command


def test_the_decoy_sites_own_log_is_still_kept_even_through_the_firewall() -> None:
    cluster = FakeCluster()
    kept: list[str] = []
    _run(cluster, "web-firewall-bypass", firewall_image=FIREWALL_IMAGE, keep_log=kept.append)
    assert (("GET", f"{DECOY_PATH}/log")) in [(m, p) for m, p, _ in cluster.calls]
    assert kept


def test_the_firewall_pod_is_told_to_proxy_to_the_decoy_sites_address() -> None:
    cluster = FakeCluster()
    _run(cluster, "web-firewall-bypass", firewall_image=FIREWALL_IMAGE)
    firewall_pods = [
        body
        for m, p, body in cluster.calls
        if m == "POST"
        and p == POD_PATH
        and body
        and body["metadata"]["name"] == FIREWALL_TARGET_NAME
    ]
    assert len(firewall_pods) == 1
    command = firewall_pods[0]["spec"]["containers"][0]["command"]
    assert "http://10.1.2.3:" in " ".join(command)
    assert firewall_pods[0]["metadata"]["namespace"] == NAMESPACE


def test_every_firewall_object_is_deleted_even_when_the_attacker_pod_fails() -> None:
    cluster = FakeCluster()
    original = cluster.send

    def attacker_create_fails(
        method: str, path: str, body: dict[str, Any] | None
    ) -> tuple[int, str]:
        if (
            method == "POST"
            and path == POD_PATH
            and body
            and body["metadata"]["name"] != (FIREWALL_TARGET_NAME)
        ):
            return 500, "{}"
        return original(method, path, body)

    cluster.send = attacker_create_fails  # type: ignore[method-assign]
    _run(cluster, "web-firewall-bypass", firewall_image=FIREWALL_IMAGE)
    deletes = [p for m, p, _b in cluster.calls if m == "DELETE"]
    assert FIREWALL_PATH in deletes
    assert f"{CONFIGMAP_PATH}/{FIREWALL_RULES_CONFIGMAP}" in deletes
    assert f"{POLICY_PATH}/tremor-{FIREWALL_TARGET_NAME}-ingress" in deletes
    assert f"{POLICY_PATH}/tremor-{FIREWALL_TARGET_NAME}-egress" in deletes
    assert f"{POLICY_PATH}/tremor-{FIREWALL_TARGET_NAME}-attacker-egress" in deletes


def test_every_firewall_object_is_deleted_when_the_firewall_itself_never_gets_an_address() -> None:
    cluster = FakeCluster()
    original = cluster.send

    def no_firewall_address(method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        if method == "GET" and path == FIREWALL_PATH:
            return 404, "{}"
        return original(method, path, body)

    cluster.send = no_firewall_address  # type: ignore[method-assign]
    result = _run(cluster, "web-firewall-bypass", firewall_image=FIREWALL_IMAGE)
    assert result.steps[0].outcome == "error"
    # No attacker pod was ever created: only the firewall's own pod.
    assert sum(1 for m, p, _b in cluster.calls if m == "POST" and p == POD_PATH) == 1
    deletes = [p for m, p, _b in cluster.calls if m == "DELETE"]
    assert FIREWALL_PATH in deletes


def test_firewall_objects_apply_the_rules_before_the_pod_and_admit_only_attacker_pods() -> None:
    objects = firewall_objects(
        NAMESPACE, api_group=GROUP, image=FIREWALL_IMAGE, upstream_ip="10.1.2.3"
    )
    kinds = [obj["kind"] for obj in objects]
    assert kinds == ["ConfigMap", "Pod", "NetworkPolicy", "NetworkPolicy", "NetworkPolicy"]
    ingress, egress = objects[2], objects[3]
    assert ingress["spec"]["ingress"][0]["from"][0]["podSelector"]["matchLabels"] == {
        f"{GROUP}/attack-role": "attacker"
    }
    assert egress["spec"]["egress"][0]["to"][0]["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": WEB_TARGET_NAME
    }


def test_attacker_pods_are_let_out_to_the_firewall() -> None:
    # The decoy web target's own egress policy only names the web target, so without this
    # the attacker's traffic to the firewall is dropped by the namespace's deny-all default
    # and the request hangs until it times out, rather than failing fast.
    objects = firewall_objects(
        NAMESPACE, api_group=GROUP, image=FIREWALL_IMAGE, upstream_ip="10.1.2.3"
    )
    attacker_egress = objects[4]
    assert attacker_egress["kind"] == "NetworkPolicy"
    assert attacker_egress["spec"]["podSelector"]["matchLabels"] == {
        f"{GROUP}/attack-role": "attacker"
    }
    assert attacker_egress["spec"]["egress"][0]["to"][0]["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": FIREWALL_TARGET_NAME
    }
    assert attacker_egress["spec"]["egress"][0]["ports"] == [
        {"protocol": "TCP", "port": FIREWALL_PORT}
    ]


def test_every_firewall_rule_is_on_one_line() -> None:
    # LeWAF's proxy reads the rules file line by line. A rule split with a backslash fails to
    # load, and the proxy then answers 500 to every request.
    rules = [line for line in FIREWALL_RULES.splitlines() if line and not line.startswith("#")]
    assert len(rules) == 5
    for line in rules:
        assert line.startswith("SecRule "), line
        assert '"id:' in line, line
        assert not line.endswith("\\"), line
