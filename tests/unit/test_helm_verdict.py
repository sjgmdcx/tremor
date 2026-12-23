"""The verdict endpoint in the chart: a Service, its token, and who may reach it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor.toolconfig import ToolConfig
from tremor.verdict import READY_PATH, TOKEN_ENV

from .helm_chart import (
    JOB,
    NAMESPACE,
    RUNNER,
    Rbac,
    base_values,
    named,
    of_kind,
    render,
    render_raw,
)
from .psa import restricted_violations

NAME = "tremor-verdict"
PEER = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "chaos-mesh"}}}
SCRAPER = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "monitoring"}}}
SECRET = {"existingSecret": "tremor-verdict"}


def _values(
    config: dict[str, Any] | None = None, *, metrics: Any = None, **endpoint: Any
) -> dict[str, Any]:
    tool = {"verdictEndpoint": {}} if config is None else config
    values: dict[str, Any] = {
        "config": {"toolConfig": yaml.safe_dump(tool)},
        "verdictEndpoint": {"credentials": SECRET, **endpoint},
    }
    return values if metrics is None else {**values, "metrics": metrics}


def _pod(docs: list[dict[str, Any]]) -> dict[str, Any]:
    spec: dict[str, Any] = named(docs, "Deployment", "tremor-runner")["spec"]["template"]["spec"]
    return spec


def test_nothing_is_published_by_default(tmp_path: Path) -> None:
    docs = render(tmp_path)
    assert not of_kind(docs, "Service")
    (container,) = _pod(docs)["containers"]
    assert "ports" not in container
    assert "readinessProbe" not in container
    assert TOKEN_ENV not in {e["name"] for e in container["env"]}


@pytest.mark.parametrize("port", [None, 9000])
def test_the_service_reaches_the_port_the_runner_listens_on(
    tmp_path: Path, port: int | None
) -> None:
    config = {"verdictEndpoint": {} if port is None else {"port": port}}
    docs = render(tmp_path, _values(config))
    endpoint = ToolConfig.model_validate(config).verdict_endpoint
    assert endpoint is not None
    (container,) = _pod(docs)["containers"]
    ports = {p["name"]: p["containerPort"] for p in container["ports"]}
    assert ports == {"verdict": endpoint.port}
    service = named(docs, "Service", NAME)["spec"]
    assert service["type"] == "ClusterIP"
    assert service["ports"] == [
        {"name": "http", "port": 80, "targetPort": "verdict", "protocol": "TCP"}
    ]
    labels = named(docs, "Deployment", "tremor-runner")["spec"]["template"]["metadata"]["labels"]
    assert service["selector"].items() <= labels.items()
    # A replica gets polls only once it can answer them.
    assert container["readinessProbe"]["httpGet"] == {"path": READY_PATH, "port": "verdict"}


def test_the_runner_gets_the_token_and_nothing_else_from_the_secret(tmp_path: Path) -> None:
    docs = render(tmp_path, _values())
    (container,) = _pod(docs)["containers"]
    assert "envFrom" not in container
    (token,) = [e for e in container["env"] if e["name"] == TOKEN_ENV]
    assert token["valueFrom"] == {"secretKeyRef": {"name": "tremor-verdict", "key": TOKEN_ENV}}
    assert not Rbac(docs).can(RUNNER, "get", "secrets", namespace=NAMESPACE)
    assert restricted_violations(_pod(docs)) == []


def test_an_empty_key_is_off_in_the_chart_as_in_tremor(tmp_path: Path) -> None:
    config: dict[str, Any] = {"verdictEndpoint": None}
    assert ToolConfig.model_validate(config).verdict_endpoint is None
    assert not of_kind(render(tmp_path, _values(config)), "Service")


def test_it_needs_a_secret(tmp_path: Path) -> None:
    values = _values(credentials={"existingSecret": ""})
    result = render_raw({**base_values(), **values}, tmp_path)
    assert result.returncode != 0
    assert "verdictEndpoint.credentials.existingSecret" in result.stderr


def test_only_the_named_peers_reach_it_and_only_on_its_port(tmp_path: Path) -> None:
    def ingress(values: dict[str, Any]) -> Any:
        return named(render(tmp_path, values), "NetworkPolicy", "tremor-runner")["spec"]["ingress"]

    assert ingress(_values()) == []
    verdict = {"from": [PEER], "ports": [{"port": 9465, "protocol": "TCP"}]}
    assert ingress(_values(allowFrom=[PEER])) == [verdict]
    # Without the endpoint there is nothing to reach.
    assert ingress(_values({}, allowFrom=[PEER])) == []
    both = _values(
        {"verdictEndpoint": {}, "telemetry": {"metrics": {}}},
        allowFrom=[PEER],
        metrics={"scrapeFrom": [SCRAPER]},
    )
    scrape = {"from": [SCRAPER], "ports": [{"port": 9464, "protocol": "TCP"}]}
    assert ingress(both) == [scrape, verdict]


def test_the_accounts_already_have_every_right_it_needs(tmp_path: Path) -> None:
    off, on = Rbac(render(tmp_path)), Rbac(render(tmp_path, _values()))
    for who in (RUNNER, JOB):
        assert on.rules_for(who, NAMESPACE) == off.rules_for(who, NAMESPACE)
    for verb in ("create", "patch"):
        assert on.can(JOB, verb, "configmaps", namespace=NAMESPACE)
    assert on.can(RUNNER, "get", "configmaps", namespace=NAMESPACE)
