"""The chart's optional console pod: reads reports, and can do nothing else."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from tremor.cli import _parser
from tremor.handoff import VOLUME_DIR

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

NAME = "tremor-console"
VOLUME = {"volume": {"claim": "tremor-reports"}}
BUCKET = {"bucket": {"name": "acme-chaos", "region": "eu-west-1"}}


def _values(reports: dict[str, Any] | None, **console: Any) -> dict[str, Any]:
    config = yaml.safe_dump({"reports": reports}) if reports else ""
    return {"console": {"enabled": True, **console}, "config": {"toolConfig": config}}


def _pod(docs: list[dict[str, Any]]) -> dict[str, Any]:
    spec: dict[str, Any] = named(docs, "Deployment", NAME)["spec"]["template"]["spec"]
    return spec


def _refused(tmp_path: Path, values: dict[str, Any]) -> str:
    result = render_raw({**base_values(), **values}, tmp_path)
    assert result.returncode != 0
    return result.stderr


def test_there_is_no_console_unless_asked(tmp_path: Path) -> None:
    docs = render(tmp_path, {"config": {"toolConfig": yaml.safe_dump({"reports": VOLUME})}})
    assert not [d for d in docs if "console" in d["metadata"]["name"]]


def test_the_console_reads_the_reports_volume_and_cannot_write_it(tmp_path: Path) -> None:
    docs = render(tmp_path, _values(VOLUME))
    pod = _pod(docs)
    (container,) = pod["containers"]
    (mount,) = [m for m in container["volumeMounts"] if m["name"] == "reports"]
    assert mount == {"name": "reports", "mountPath": str(VOLUME_DIR), "readOnly": True}
    (volume,) = [v for v in pod["volumes"] if v["name"] == "reports"]
    assert volume["persistentVolumeClaim"] == {"claimName": "tremor-reports", "readOnly": True}
    args = _parser().parse_args(container["args"])
    assert args.report_dir == str(VOLUME_DIR)
    assert not args.bucket


def test_the_console_reads_the_bucket_named_in_the_tool_config(tmp_path: Path) -> None:
    values = _values(BUCKET, credentials={"existingSecret": "console-reader"})
    values["serviceAccounts"] = {"console": {"annotations": {"example.com/role": "reader"}}}
    docs = render(tmp_path, values)
    pod = _pod(docs)
    (container,) = pod["containers"]
    assert _parser().parse_args(container["args"]).bucket
    assert not [v for v in pod["volumes"] if "persistentVolumeClaim" in v]
    assert {"name": "TREMOR_CONFIG", "value": "/etc/tremor/config.yaml"} in container["env"]
    # Its own credentials, which need only read the bucket. Never the run Jobs'.
    assert container["envFrom"] == [{"secretRef": {"name": "console-reader"}}]
    account = named(docs, "ServiceAccount", NAME)
    assert account["metadata"]["annotations"] == {"example.com/role": "reader"}


def test_with_both_stores_the_volume_is_read_unless_the_values_say_bucket(tmp_path: Path) -> None:
    both = {**VOLUME, **BUCKET}
    for read_from, bucket in (("", False), ("volume", False), ("bucket", True)):
        (container,) = _pod(render(tmp_path, _values(both, readFrom=read_from)))["containers"]
        assert _parser().parse_args(container["args"]).bucket is bucket, read_from


def test_a_console_with_nothing_to_read_is_refused(tmp_path: Path) -> None:
    assert "console.enabled needs reports" in _refused(tmp_path, _values(None))
    assert "reports.bucket" in _refused(tmp_path, _values(VOLUME, readFrom="bucket"))
    assert "reports.volume" in _refused(tmp_path, _values(BUCKET, readFrom="volume"))


def test_the_console_pod_passes_pod_security_restricted(tmp_path: Path) -> None:
    for reports in (VOLUME, BUCKET):
        pod = _pod(render(tmp_path, _values(reports)))
        assert restricted_violations(pod) == []
        assert pod["containers"][0]["securityContext"]["readOnlyRootFilesystem"] is True


def test_the_console_has_no_rights_and_no_token(tmp_path: Path) -> None:
    docs = render(tmp_path, _values(VOLUME))
    who = Subject(NAMESPACE, NAME)
    rbac = Rbac(docs)
    assert rbac.rules_for(who, NAMESPACE) == []
    assert not rbac.has_cluster_binding(who)
    assert _pod(docs)["serviceAccountName"] == NAME
    assert _pod(docs)["automountServiceAccountToken"] is False
    assert named(docs, "ServiceAccount", NAME)["automountServiceAccountToken"] is False


def test_nothing_publishes_the_console(tmp_path: Path) -> None:
    """It has no sign-in yet, so it is reached with kubectl port-forward only."""
    docs = render(tmp_path, _values(VOLUME))
    assert not of_kind(docs, "Service")
    assert not of_kind(docs, "Ingress")
    assert named(docs, "NetworkPolicy", NAME)["spec"]["ingress"] == []


def test_the_kubelet_checks_the_health_port_only(tmp_path: Path) -> None:
    (container,) = _pod(render(tmp_path, _values(VOLUME)))["containers"]
    args = _parser().parse_args(container["args"])
    ports = {p["name"]: p["containerPort"] for p in container["ports"]}
    assert ports == {"health": args.health_port}
    assert container["livenessProbe"]["httpGet"] == {"path": "/livez", "port": "health"}
    assert container["readinessProbe"]["httpGet"] == {"path": "/readyz", "port": "health"}


def test_the_console_never_reaches_the_api_server(tmp_path: Path) -> None:
    egress = named(render(tmp_path, _values(VOLUME)), "NetworkPolicy", NAME)["spec"]["egress"]
    assert egress == []
    egress = named(render(tmp_path, _values(BUCKET)), "NetworkPolicy", NAME)["spec"]["egress"]
    assert {p["port"] for rule in egress for p in rule["ports"]} == {53, 443}
    rule = {"ports": [{"port": 9000, "protocol": "TCP"}]}
    values = {**_values(BUCKET), "networkPolicy": {"console": {"extraEgress": [rule]}}}
    egress = named(render(tmp_path, values), "NetworkPolicy", NAME)["spec"]["egress"]
    assert rule in egress


def test_a_changed_tool_config_restarts_the_console(tmp_path: Path) -> None:
    def checksum(name: str) -> str:
        reports = {"bucket": {**BUCKET["bucket"], "name": name}}
        deploy = named(render(tmp_path, _values(reports)), "Deployment", NAME)
        return str(deploy["spec"]["template"]["metadata"]["annotations"]["checksum/config"])

    assert checksum("acme-chaos") != checksum("other-chaos")


def test_one_replica_is_replaced_not_doubled(tmp_path: Path) -> None:
    """A ReadWriteOnce volume can stay attached to one node only."""
    spec = named(render(tmp_path, _values(VOLUME)), "Deployment", NAME)["spec"]
    assert spec["replicas"] == 1
    assert spec["strategy"] == {"type": "Recreate"}
