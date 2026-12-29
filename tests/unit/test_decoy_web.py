"""The decoy web target: its access log, its pages, and the two network policies around it."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any

import pytest

from tremor.attack_setup import PROBE_SA, setup_plan
from tremor.decoy_web import (
    WEB_PORT,
    WEB_TARGET_NAME,
    access_log_line,
    attacker_labels,
    make_server,
    web_target_plan,
)

API_GROUP = "tremor.example.test"
NAMESPACE = "decoy-web"
IMAGE = "ghcr.io/example/tremor-runner@sha256:abc"
FIXED = datetime(2026, 12, 29, 16, 40, 0, 123000, tzinfo=timezone.utc)


def _by_kind(objects: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [o for o in objects if o["kind"] == kind]


def _target_objects() -> list[dict[str, Any]]:
    return web_target_plan(NAMESPACE, api_group=API_GROUP, image=IMAGE)


def test_a_log_line_has_the_fields_artex_reads_with_millisecond_time() -> None:
    line = access_log_line(
        when=FIXED,
        source="10.0.0.7",
        method="GET",
        uri="/?q=1",
        protocol="HTTP/1.1",
        status=200,
        size=42,
        referer="",
        user_agent="curl/8.5",
        content_length="",
        transfer_encoding="",
        content_type="",
    )
    record = json.loads(line)
    assert record == {
        "time": "2026-12-29T16:40:00.123Z",
        "source": "10.0.0.7",
        "user": "",
        "method": "GET",
        "uri": "/?q=1",
        "protocol": "HTTP/1.1",
        "status": 200,
        "bytes": 42,
        "referer": "",
        "userAgent": "curl/8.5",
        "contentLength": "",
        "transferEncoding": "",
        "contentType": "",
    }
    assert "\n" not in line


@pytest.fixture
def server() -> Iterator[tuple[str, list[str]]]:
    lines: list[str] = []
    httpd = make_server("127.0.0.1", 0, lines.append, now=lambda: FIXED)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}", lines
    finally:
        httpd.shutdown()
        httpd.server_close()


def _request(url: str, method: str = "GET") -> int:
    req = urllib.request.Request(  # noqa: S310
        url, method=method, headers={"User-Agent": "probe-test"}
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            return int(resp.status)
    except urllib.error.HTTPError as exc:
        return exc.code


def test_each_request_is_logged_and_the_health_check_is_not(
    server: tuple[str, list[str]],
) -> None:
    base, lines = server
    assert _request(f"{base}/") == 200
    assert _request(f"{base}/missing") == 404
    assert _request(f"{base}/", method="POST") == 405
    assert _request(f"{base}/healthz") == 200

    records = [json.loads(line) for line in lines]
    assert [(r["method"], r["uri"], r["status"]) for r in records] == [
        ("GET", "/", 200),
        ("GET", "/missing", 404),
        ("POST", "/", 405),
    ]
    assert all(r["source"] == "127.0.0.1" for r in records)
    assert all(r["userAgent"] == "probe-test" for r in records)
    assert all(r["time"] == "2026-12-29T16:40:00.123Z" for r in records)


def test_the_home_page_is_harmless_and_says_what_it_is(server: tuple[str, list[str]]) -> None:
    base, _lines = server
    with urllib.request.urlopen(f"{base}/", timeout=5) as resp:  # noqa: S310
        body = resp.read().decode()
    assert "decoy" in body.lower()
    assert "password" not in body.lower()


def test_the_target_pod_is_unprivileged_has_no_token_and_no_rights() -> None:
    (pod,) = _by_kind(_target_objects(), "Pod")
    assert pod["metadata"]["name"] == WEB_TARGET_NAME
    assert pod["metadata"]["namespace"] == NAMESPACE
    spec = pod["spec"]
    assert spec["serviceAccountName"] == PROBE_SA
    assert spec["automountServiceAccountToken"] is False
    assert spec["hostNetwork"] is False
    assert spec["restartPolicy"] == "Always"
    (container,) = spec["containers"]
    assert container["image"] == IMAGE
    assert container["command"] == ["python3", "-m", "tremor.decoy_web"]
    assert container["ports"] == [{"containerPort": WEB_PORT, "protocol": "TCP"}]
    security = container["securityContext"]
    assert security["privileged"] is False
    assert security["allowPrivilegeEscalation"] is False
    assert security["runAsNonRoot"] is True
    assert security["readOnlyRootFilesystem"] is True
    assert security["capabilities"] == {"drop": ["ALL"]}


def test_only_attacker_pods_may_reach_the_target() -> None:
    ingress = [
        o
        for o in _by_kind(_target_objects(), "NetworkPolicy")
        if "Ingress" in o["spec"]["policyTypes"]
    ]
    (policy,) = ingress
    spec = policy["spec"]
    assert spec["podSelector"]["matchLabels"] == _target_labels()
    (rule,) = spec["ingress"]
    assert rule["from"] == [{"podSelector": {"matchLabels": attacker_labels(API_GROUP)}}]
    assert rule["ports"] == [{"protocol": "TCP", "port": WEB_PORT}]


def test_attacker_egress_is_opened_to_the_target_alone() -> None:
    egress = [
        o
        for o in _by_kind(_target_objects(), "NetworkPolicy")
        if "Egress" in o["spec"]["policyTypes"]
    ]
    (policy,) = egress
    spec = policy["spec"]
    assert spec["podSelector"]["matchLabels"] == attacker_labels(API_GROUP)
    (rule,) = spec["egress"]
    assert rule["to"] == [{"podSelector": {"matchLabels": _target_labels()}}]
    assert rule["ports"] == [{"protocol": "TCP", "port": WEB_PORT}]
    # No DNS, no address range and no namespace selector: the attacker reaches the target by IP.
    assert set(rule) == {"to", "ports"}


def test_the_target_and_its_policies_come_after_the_deny_all_egress_policy() -> None:
    plan = setup_plan(NAMESPACE, api_group=API_GROUP, extra=_target_objects())
    names = [(o["kind"], o["metadata"]["name"]) for o in plan]
    deny_all = names.index(("NetworkPolicy", "tremor-deny-all-egress"))
    pod = names.index(("Pod", WEB_TARGET_NAME))
    assert deny_all < pod
    assert names[-2:] == [
        ("ValidatingAdmissionPolicy", f"tremor-dry-run-{NAMESPACE}"),
        ("ValidatingAdmissionPolicyBinding", f"tremor-dry-run-{NAMESPACE}"),
    ]


def test_the_plan_is_only_built_for_the_namespace_it_names() -> None:
    for obj in _target_objects():
        if obj["kind"] == "Pod":
            assert obj["metadata"]["namespace"] == NAMESPACE
        assert obj["metadata"]["namespace"] == NAMESPACE


def _target_labels() -> dict[str, str]:
    (pod,) = _by_kind(_target_objects(), "Pod")
    return dict(pod["metadata"]["labels"])
