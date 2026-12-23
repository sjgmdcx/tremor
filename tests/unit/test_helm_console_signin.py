"""The console pod with sign-in: published by a Service, and able to record approvals."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from tremor.apigroup import DEFAULT_API_GROUP
from tremor.cli import _parser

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
from .signers import CONSOLE, key_line

NAME = "tremor-console"
GROUP = DEFAULT_API_GROUP
WHO = Subject(NAMESPACE, NAME)
PROXY = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress"}}}
SECRET = {"existingSecret": "tremor-console"}


def _config(url: str = "https://tremor.example", **approvals: Any) -> dict[str, Any]:
    return {
        "reports": {"volume": {"claim": "tremor-reports"}},
        "console": {"signIn": {"issuer": "https://idp.example", "clientId": "tremor", "url": url}},
        "approvals": {
            "approvers": [{"name": "bob", "signIn": "bob@acme.example"}],
            "consoleKey": key_line(CONSOLE),
            **approvals,
        },
    }


def _values(config: dict[str, Any], **console: Any) -> dict[str, Any]:
    return {
        "console": {"enabled": True, **console},
        "config": {"toolConfig": yaml.safe_dump(config)},
    }


def _approving(**console: Any) -> dict[str, Any]:
    return _values(_config(), approvals={"enabled": True}, credentials=SECRET, **console)


def _pod(docs: list[dict[str, Any]]) -> dict[str, Any]:
    spec: dict[str, Any] = named(docs, "Deployment", NAME)["spec"]["template"]["spec"]
    return spec


def _refused(tmp_path: Path, values: dict[str, Any]) -> str:
    result = render_raw({**base_values(), **values}, tmp_path)
    assert result.returncode != 0
    return result.stderr


def test_sign_in_in_the_tool_config_publishes_the_console(tmp_path: Path) -> None:
    docs = render(tmp_path, _values(_config(), credentials=SECRET, allowFrom=[PROXY]))
    (container,) = _pod(docs)["containers"]
    args = _parser().parse_args(container["args"])
    assert args.sign_in
    assert not args.approvals
    assert container["envFrom"] == [{"secretRef": {"name": "tremor-console"}}]
    ports = {p["name"]: p["containerPort"] for p in container["ports"]}
    assert ports == {"http": args.port, "health": args.health_port}

    service = named(docs, "Service", NAME)["spec"]
    assert service["type"] == "ClusterIP"
    assert service["ports"] == [
        {"name": "http", "port": 80, "targetPort": "http", "protocol": "TCP"}
    ]
    labels = named(docs, "Deployment", NAME)["spec"]["template"]["metadata"]["labels"]
    assert service["selector"].items() <= labels.items()


def test_only_the_named_peers_reach_it_and_only_on_its_port(tmp_path: Path) -> None:
    docs = render(tmp_path, _values(_config(), allowFrom=[PROXY]))
    policy = named(docs, "NetworkPolicy", NAME)["spec"]
    assert policy["ingress"] == [{"from": [PROXY], "ports": [{"port": 8765, "protocol": "TCP"}]}]
    # None named: nothing reaches it, rather than everything.
    docs = render(tmp_path, _values(_config()))
    assert named(docs, "NetworkPolicy", NAME)["spec"]["ingress"] == []


def test_it_reaches_the_identity_provider(tmp_path: Path) -> None:
    egress = named(render(tmp_path, _values(_config())), "NetworkPolicy", NAME)["spec"]["egress"]
    assert {p["port"] for rule in egress for p in rule["ports"]} == {53, 443}


def test_a_localhost_url_is_sign_in_without_publishing(tmp_path: Path) -> None:
    """For trying sign-in over kubectl port-forward."""
    docs = render(tmp_path, _values(_config("http://localhost:8765"), allowFrom=[PROXY]))
    assert _parser().parse_args(_pod(docs)["containers"][0]["args"]).sign_in
    assert not of_kind(docs, "Service")
    assert named(docs, "NetworkPolicy", NAME)["spec"]["ingress"] == []


def test_signing_in_alone_gives_no_rights_and_no_token(tmp_path: Path) -> None:
    docs = render(tmp_path, _values(_config()))
    assert Rbac(docs).rules_for(WHO, NAMESPACE) == []
    assert _pod(docs)["automountServiceAccountToken"] is False


def test_approving_adds_exactly_the_rights_it_needs(tmp_path: Path) -> None:
    docs = render(tmp_path, _approving())
    assert _parser().parse_args(_pod(docs)["containers"][0]["args"]).approvals
    assert _pod(docs)["automountServiceAccountToken"] is True
    assert named(docs, "ServiceAccount", NAME)["automountServiceAccountToken"] is False
    rbac = Rbac(docs)
    granted = {
        (group, resource, verb)
        for rule in rbac.rules_for(WHO, NAMESPACE)
        for group in rule["apiGroups"]
        for resource in rule["resources"]
        for verb in rule["verbs"]
    }
    assert granted == {
        (GROUP, "experiments", "get"),
        (GROUP, "experiments", "list"),
        (GROUP, "experimentapprovals", "list"),
        (GROUP, "experimentapprovals", "create"),
        (GROUP, "experimentapprovals", "patch"),
    }
    assert not rbac.has_cluster_binding(WHO)
    assert rbac.namespaces_with_bindings(WHO) == {NAMESPACE}


def test_approving_reaches_the_api_server(tmp_path: Path) -> None:
    values = _approving()
    values["networkPolicy"] = {"apiServer": {"cidrs": ["10.0.0.1/32"], "ports": [6443]}}
    egress = named(render(tmp_path, values), "NetworkPolicy", NAME)["spec"]["egress"]
    assert {
        "to": [{"ipBlock": {"cidr": "10.0.0.1/32"}}],
        "ports": [{"port": 6443, "protocol": "TCP"}],
    } in egress


def test_approving_needs_sign_in_a_key_and_a_secret(tmp_path: Path) -> None:
    enabled = {"approvals": {"enabled": True}, "credentials": SECRET}
    config = _config()
    del config["console"]
    assert "console.signIn" in _refused(tmp_path, _values(config, **enabled))
    config = _config()
    del config["approvals"]["consoleKey"]
    assert "approvals.consoleKey" in _refused(tmp_path, _values(config, **enabled))
    error = _refused(tmp_path, _values(_config(), approvals={"enabled": True}))
    assert "console.credentials.existingSecret" in error


def test_the_pod_still_passes_pod_security_restricted(tmp_path: Path) -> None:
    assert restricted_violations(_pod(render(tmp_path, _approving()))) == []
