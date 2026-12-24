"""runner.implementation: go changes the runner's own pod and what it needs, nothing else."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from .helm_chart import DIGEST, NAMESPACE, base_values, named, of_kind, render, render_raw
from .psa import restricted_violations

GO_DIGEST = "sha256:" + "b" * 64
GO: dict[str, Any] = {"runner": {"implementation": "go", "goImage": {"digest": GO_DIGEST}}}
PYTHON_IMAGE = f"ghcr.io/example/tremor-runner@{DIGEST}"


def _runner(docs: list[dict[str, Any]]) -> dict[str, Any]:
    pod: dict[str, Any] = named(docs, "Deployment", "tremor-runner")["spec"]["template"]["spec"]
    return pod


def _env(docs: list[dict[str, Any]]) -> dict[str, Any]:
    return {e["name"]: e.get("value") for e in _runner(docs)["containers"][0]["env"]}


def _job_rules(docs: list[dict[str, Any]]) -> str:
    name = f"tremor-{NAMESPACE}-job-guard"
    spec = named(docs, "ValidatingAdmissionPolicy", name)["spec"]
    return "\n".join(r["expression"] for r in [*spec["variables"], *spec["validations"]])


def test_python_is_the_default(tmp_path: Path) -> None:
    docs = render(tmp_path)
    assert _runner(docs)["containers"][0]["image"] == PYTHON_IMAGE
    assert "TREMOR_SERVICE_ACCOUNT" not in _env(docs)
    assert "'recover'" not in _job_rules(docs)
    names = {d["metadata"]["name"] for d in of_kind(docs, "NetworkPolicy")}
    assert names == {"tremor-runner", "tremor-job"}


def test_the_go_runner_has_its_own_image_and_starts_the_python_one(tmp_path: Path) -> None:
    docs = render(tmp_path, GO)
    (container,) = _runner(docs)["containers"]
    assert container["image"] == f"ghcr.io/example/tremor-runner-go@{GO_DIGEST}"
    assert container["args"] == ["runner", "--namespace", NAMESPACE]
    assert _env(docs)["TREMOR_RUNNER_IMAGE"] == PYTHON_IMAGE
    assert _env(docs)["TREMOR_SERVICE_ACCOUNT"] == "tremor-runner"
    assert PYTHON_IMAGE in _job_rules(docs)
    assert not restricted_violations(_runner(docs))


def test_its_image_can_have_a_repository_of_its_own(tmp_path: Path) -> None:
    image = {"repository": "registry.example/go", "digest": GO_DIGEST}
    docs = render(tmp_path, {"runner": {"implementation": "go", "goImage": image}})
    assert _runner(docs)["containers"][0]["image"] == f"registry.example/go@{GO_DIGEST}"


@pytest.mark.parametrize("runner", [{"implementation": "go"}, {"implementation": "rust"}])
def test_an_unpinned_or_unknown_runner_is_refused(tmp_path: Path, runner: dict[str, Any]) -> None:
    result = render_raw({**base_values(), "runner": runner}, tmp_path)
    assert result.returncode != 0
    assert "goImage.digest" in result.stderr or "implementation" in result.stderr


def test_a_recovery_job_may_reach_what_the_python_runner_reaches(tmp_path: Path) -> None:
    egress = [{"ports": [{"port": 31768, "protocol": "TCP"}]}]
    docs = render(tmp_path, {**GO, "networkPolicy": {"runner": {"extraEgress": egress}}})
    recover = named(docs, "NetworkPolicy", "tremor-recover")["spec"]
    runner = named(docs, "NetworkPolicy", "tremor-runner")["spec"]
    assert recover["podSelector"]["matchLabels"] == {
        "app.kubernetes.io/name": "tremor",
        "app.kubernetes.io/component": "recover",
    }
    assert recover["egress"] == runner["egress"]
    assert egress[0] in recover["egress"]
    assert recover["ingress"] == []


def test_the_job_guard_allows_one_exact_recovery_command(tmp_path: Path) -> None:
    rules = _job_rules(render(tmp_path, GO))
    exact = f"c.args == ['recover', '--ledger-namespace', '{NAMESPACE}', '--by', 'tremor-runner']"
    assert exact in rules
    assert "'run-resource'" in rules


def test_nothing_else_in_the_chart_changes(tmp_path: Path) -> None:
    changed = {
        ("Deployment", "tremor-runner"),
        ("ValidatingAdmissionPolicy", f"tremor-{NAMESPACE}-job-guard"),
        ("NetworkPolicy", "tremor-recover"),
    }

    def rest(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [d for d in docs if (d["kind"], d["metadata"]["name"]) not in changed]

    assert rest(render(tmp_path, GO)) == rest(render(tmp_path))
