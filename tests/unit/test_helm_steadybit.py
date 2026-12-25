"""The chart's optional Steadybit extension: what it may do, and who may call it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tremor.cli import _parser
from tremor.resources import api_group
from tremor.steadybit import ServerSettings, check_settings

from .helm_chart import (
    NAMESPACE,
    Rbac,
    Subject,
    base_values,
    named,
    of_kind,
    render,
    render_raw,
)
from .psa import restricted_violations

NAME = "tremor-steadybit"
WHO = Subject(NAMESPACE, NAME)
AGENT = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "steadybit-agent"}}}
TLS = {"existingSecret": "extension-tls", "clientCASecret": "agent-ca"}


def _values(**settings: Any) -> dict[str, Any]:
    return {"steadybit": {"enabled": True, "clusterName": "prod-eu", "tls": TLS, **settings}}


def _pod(docs: list[dict[str, Any]]) -> dict[str, Any]:
    spec: dict[str, Any] = named(docs, "Deployment", NAME)["spec"]["template"]["spec"]
    return spec


def _args(docs: list[dict[str, Any]]) -> Any:
    return _parser().parse_args(_pod(docs)["containers"][0]["args"])


def test_there_is_no_extension_unless_asked(tmp_path: Path) -> None:
    assert not [d for d in render(tmp_path) if d["metadata"]["name"].startswith(NAME)]


def test_it_may_read_experiments_and_ask_for_runs_and_nothing_else(tmp_path: Path) -> None:
    rbac = Rbac(render(tmp_path, _values()))
    allowed = {
        (verb, resource)
        for rule in rbac.rules_for(WHO, NAMESPACE)
        for verb in rule["verbs"]
        for resource in rule["resources"]
    }
    requests = {(v, "experimentrunrequests") for v in ("create", "get", "list", "watch", "patch")}
    assert allowed == requests | {("get", "experiments"), ("list", "experiments")}
    assert rbac.can(WHO, "list", "experiments", group=api_group(), namespace=NAMESPACE)
    assert not rbac.has_cluster_binding(WHO)


def test_it_does_not_let_other_tools_ask(tmp_path: Path) -> None:
    docs = render(tmp_path, _values())
    for binding in of_kind(docs, "RoleBinding"):
        if binding["roleRef"]["name"] == "tremor-requester":
            assert [s["name"] for s in binding["subjects"]] == [NAME]


def test_the_server_accepts_its_own_settings(tmp_path: Path) -> None:
    docs = render(tmp_path, _values())
    args = _args(docs)
    assert args.namespace == NAMESPACE
    assert args.cluster_name == "prod-eu"
    settings = ServerSettings(args.host, args.port, args.tls_cert, args.tls_key, args.client_ca)
    check_settings(settings)
    pod = _pod(docs)
    volumes = {v["name"]: v.get("secret") for v in pod["volumes"]}
    assert volumes["tls"] == {"secretName": "extension-tls"}
    # Not the authority's key, which a Secret from cert-manager holds as well.
    assert volumes["client-ca"] == {
        "secretName": "agent-ca",
        "items": [{"key": "ca.crt", "path": "ca.crt"}],
    }
    mounts = {m["name"]: m["mountPath"] for m in pod["containers"][0]["volumeMounts"]}
    assert args.tls_cert == f"{mounts['tls']}/tls.crt"
    assert args.tls_key == f"{mounts['tls']}/tls.key"
    assert args.client_ca == f"{mounts['client-ca']}/ca.crt"


def test_it_uses_the_forks_api_group(tmp_path: Path) -> None:
    docs = render(tmp_path, {**_values(), "owner": "acme"})
    group = {"name": "TREMOR_API_GROUP", "value": "tremor.acme.github.io"}
    assert group in _pod(docs)["containers"][0]["env"]
    (rule,) = named(docs, "Role", NAME)["rules"]
    assert rule["apiGroups"] == ["tremor.acme.github.io"]


def test_the_agent_can_find_it(tmp_path: Path) -> None:
    docs = render(tmp_path, _values())
    service = named(docs, "Service", NAME)
    (port,) = service["spec"]["ports"]
    note = json.loads(
        service["metadata"]["annotations"]["steadybit.com/extension-auto-registration"]
    )
    assert note == {"extensions": [{"protocol": "https", "port": port["port"]}]}
    ports = {p["name"]: p["containerPort"] for p in _pod(docs)["containers"][0]["ports"]}
    assert ports[port["targetPort"]] == _args(docs).port
    labels = named(docs, "Deployment", NAME)["spec"]["template"]["metadata"]["labels"]
    assert service["spec"]["selector"].items() <= labels.items()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"clusterName": ""}, "steadybit.clusterName"),
        ({"tls": {**TLS, "existingSecret": ""}}, "steadybit.tls.existingSecret"),
        ({"tls": {**TLS, "clientCASecret": ""}}, "steadybit.tls.clientCASecret"),
        ({"hosts": []}, "hosts"),
    ],
)
def test_an_incomplete_set_up_is_refused(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    result = render_raw({**base_values(), **_values(**change)}, tmp_path)
    assert result.returncode != 0
    assert message in result.stderr


def test_nobody_reaches_it_until_named(tmp_path: Path) -> None:
    policy = named(render(tmp_path, _values()), "NetworkPolicy", NAME)["spec"]
    assert policy["ingress"] == []
    assert {p["port"] for rule in policy["egress"] for p in rule["ports"]} == {53, 443, 6443}
    docs = render(tmp_path, _values(allowFrom=[AGENT]))
    assert named(docs, "NetworkPolicy", NAME)["spec"]["ingress"] == [
        {"from": [AGENT], "ports": [{"port": _args(docs).port, "protocol": "TCP"}]}
    ]


def test_its_pod_is_restricted_and_checked_on_the_health_port(tmp_path: Path) -> None:
    pod = _pod(render(tmp_path, _values()))
    assert restricted_violations(pod) == []
    (container,) = pod["containers"]
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    ports = {p["name"]: p["containerPort"] for p in container["ports"]}
    assert ports["health"] == _parser().parse_args(container["args"]).health_port
    for probe in ("livenessProbe", "readinessProbe"):
        assert container[probe]["httpGet"]["port"] == "health"
