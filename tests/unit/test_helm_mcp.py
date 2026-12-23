"""The chart's optional MCP pod: gives incident tools the stored reports, over TLS."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor.cli import _parser
from tremor.handoff import VOLUME_DIR
from tremor.mcp_http import HTTPSettings, check_settings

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

NAME = "tremor-mcp"
VOLUME = {"volume": {"claim": "tremor-reports"}}
BUCKET = {"bucket": {"name": "acme-chaos", "region": "eu-west-1"}}
SATELLITE = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "resolve"}}}


def _values(reports: dict[str, Any] | None, **mcp: Any) -> dict[str, Any]:
    config = yaml.safe_dump({"reports": reports}) if reports else ""
    settings = {
        "enabled": True,
        "credentials": {"existingSecret": "tremor-mcp"},
        "tls": {"existingSecret": "tremor-mcp-tls"},
        **mcp,
    }
    return {"mcp": settings, "config": {"toolConfig": config}}


def _pod(docs: list[dict[str, Any]]) -> dict[str, Any]:
    spec: dict[str, Any] = named(docs, "Deployment", NAME)["spec"]["template"]["spec"]
    return spec


def _args(docs: list[dict[str, Any]]) -> Any:
    (container,) = _pod(docs)["containers"]
    return _parser().parse_args(container["args"])


def test_there_is_no_mcp_pod_unless_asked(tmp_path: Path) -> None:
    docs = render(tmp_path, {"config": {"toolConfig": yaml.safe_dump({"reports": VOLUME})}})
    assert not [d for d in docs if d["metadata"]["name"] == NAME]


def test_it_offers_report_tools_only_from_a_volume_it_cannot_write(tmp_path: Path) -> None:
    docs = render(tmp_path, _values(VOLUME))
    args = _args(docs)
    assert args.http
    assert args.reports_only
    assert not args.bucket
    assert args.report_dir == str(VOLUME_DIR)
    pod = _pod(docs)
    (mount,) = [m for m in pod["containers"][0]["volumeMounts"] if m["name"] == "reports"]
    assert mount == {"name": "reports", "mountPath": str(VOLUME_DIR), "readOnly": True}
    (volume,) = [v for v in pod["volumes"] if v["name"] == "reports"]
    assert volume["persistentVolumeClaim"] == {"claimName": "tremor-reports", "readOnly": True}


def test_it_reads_the_bucket_named_in_the_tool_config(tmp_path: Path) -> None:
    values = _values(BUCKET)
    values["serviceAccounts"] = {"mcp": {"annotations": {"example.com/role": "reader"}}}
    docs = render(tmp_path, values)
    assert _args(docs).bucket
    pod = _pod(docs)
    assert not [v for v in pod["volumes"] if "persistentVolumeClaim" in v]
    env = pod["containers"][0]["env"]
    assert {"name": "TREMOR_CONFIG", "value": "/etc/tremor/config.yaml"} in env
    account = named(docs, "ServiceAccount", NAME)
    assert account["metadata"]["annotations"] == {"example.com/role": "reader"}


def test_the_server_accepts_its_own_settings(tmp_path: Path) -> None:
    """TLS, a token and a remote bind, or tremor mcp would refuse to start."""
    docs = render(tmp_path, _values(VOLUME))
    args = _args(docs)
    check_settings(
        HTTPSettings(
            host=args.host,
            port=args.port,
            token="t" * 32,
            allow_remote=args.allow_remote,
            tls_cert=args.tls_cert,
            tls_key=args.tls_key,
        )
    )
    pod = _pod(docs)
    (tls,) = [v for v in pod["volumes"] if v["name"] == "tls"]
    assert tls["secret"]["secretName"] == "tremor-mcp-tls"
    (mount,) = [m for m in pod["containers"][0]["volumeMounts"] if m["name"] == "tls"]
    assert args.tls_cert == f"{mount['mountPath']}/tls.crt"
    assert args.tls_key == f"{mount['mountPath']}/tls.key"
    assert pod["containers"][0]["envFrom"] == [{"secretRef": {"name": "tremor-mcp"}}]


def test_the_service_names_are_accepted_as_hosts(tmp_path: Path) -> None:
    docs = render(tmp_path, _values(VOLUME, hosts=["tremor.acme.example"]))
    service = named(docs, "Service", NAME)
    assert service["spec"]["type"] == "ClusterIP"
    (port,) = service["spec"]["ports"]
    assert port["port"] == 443
    (container,) = _pod(docs)["containers"]
    ports = {p["name"]: p["containerPort"] for p in container["ports"]}
    assert port["targetPort"] in ports
    assert ports[port["targetPort"]] == _args(docs).port
    assert set(_args(docs).allowed_host) == {
        NAME,
        f"{NAME}.{NAMESPACE}",
        f"{NAME}.{NAMESPACE}.svc",
        f"{NAME}.{NAMESPACE}.svc.cluster.local",
        "tremor.acme.example",
    }


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"credentials": {"existingSecret": ""}}, "TREMOR_MCP_TOKEN"),
        ({"tls": {"existingSecret": ""}}, "mcp.tls.existingSecret"),
        ({"readFrom": "bucket"}, "mcp.readFrom is bucket"),
    ],
)
def test_an_incomplete_set_up_is_refused(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    result = render_raw({**base_values(), **_values(VOLUME, **change)}, tmp_path)
    assert result.returncode != 0
    assert message in result.stderr


def test_nothing_to_read_is_refused(tmp_path: Path) -> None:
    result = render_raw({**base_values(), **_values(None)}, tmp_path)
    assert result.returncode != 0
    assert "mcp.enabled needs reports" in result.stderr


def test_nobody_reaches_it_until_named(tmp_path: Path) -> None:
    policy = named(render(tmp_path, _values(VOLUME)), "NetworkPolicy", NAME)["spec"]
    assert policy["ingress"] == []
    assert policy["egress"] == []
    docs = render(tmp_path, _values(VOLUME, allowFrom=[SATELLITE]))
    policy = named(docs, "NetworkPolicy", NAME)["spec"]
    port = _args(docs).port
    assert policy["ingress"] == [
        {"from": [SATELLITE], "ports": [{"port": port, "protocol": "TCP"}]}
    ]
    assert not of_kind(docs, "Ingress")


def test_it_may_call_out_only_to_read_a_bucket(tmp_path: Path) -> None:
    egress = named(render(tmp_path, _values(BUCKET)), "NetworkPolicy", NAME)["spec"]["egress"]
    assert {p["port"] for rule in egress for p in rule["ports"]} == {53, 443}
    rule = {"ports": [{"port": 9000, "protocol": "TCP"}]}
    values = {**_values(BUCKET), "networkPolicy": {"mcp": {"extraEgress": [rule]}}}
    assert rule in named(render(tmp_path, values), "NetworkPolicy", NAME)["spec"]["egress"]


def test_it_has_no_rights_no_token_and_a_restricted_pod(tmp_path: Path) -> None:
    for reports in (VOLUME, BUCKET):
        docs = render(tmp_path, _values(reports))
        who = Subject(NAMESPACE, NAME)
        assert Rbac(docs).rules_for(who, NAMESPACE) == []
        assert not Rbac(docs).has_cluster_binding(who)
        pod = _pod(docs)
        assert pod["serviceAccountName"] == NAME
        assert pod["automountServiceAccountToken"] is False
        assert restricted_violations(pod) == []
        assert pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"] is True


def test_the_kubelet_checks_the_health_port(tmp_path: Path) -> None:
    docs = render(tmp_path, _values(VOLUME))
    (container,) = _pod(docs)["containers"]
    ports = {p["name"]: p["containerPort"] for p in container["ports"]}
    assert ports["health"] == _args(docs).health_port
    assert container["livenessProbe"]["httpGet"] == {"path": "/livez", "port": "health"}
    assert container["readinessProbe"]["httpGet"] == {"path": "/readyz", "port": "health"}


def test_the_console_and_the_mcp_pod_can_both_run(tmp_path: Path) -> None:
    docs = render(tmp_path, {**_values(VOLUME), "console": {"enabled": True}})
    selectors = [
        d["spec"]["selector"]["matchLabels"]["app.kubernetes.io/component"]
        for d in of_kind(docs, "Deployment")
    ]
    assert sorted(selectors) == ["console", "mcp", "runner"]
