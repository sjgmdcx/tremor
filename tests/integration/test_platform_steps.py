"""Tremor runs as steps of real chaos platforms, on kind.

Chaos Mesh and LitmusChaos are installed from their own charts and start the files in
examples/steps, with only the names of the image, the owner and the experiment changed. The
runner injects with the chart's permissions. Harness cannot be installed here, so only the
command its docs say it runs is tried, in a plain pod.

Opt-in: ``make kind-up helm-image e2e-steps``. Never point this at a cluster you do not own.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor.resources import APPROVAL_PLURAL, api_group

from .test_kind_helm import (
    DEMO,
    FINISHED,
    NS,
    _approval_status,
    _approve,
    _default_api_group,  # noqa: F401  a fixture that replaces the one in conftest.py
    _logs,
    _on_demand,
    _poll_verdict,
    _start,
    _wait_for,
    chaos_label,
    kubectl,
)

pytestmark = [
    pytest.mark.platform_steps,
    pytest.mark.skipif(
        os.environ.get("TREMOR_PLATFORM_STEPS") != "1", reason="TREMOR_PLATFORM_STEPS=1 not set"
    ),
]

STEPS = Path(__file__).resolve().parents[2] / "examples" / "steps"
IMAGE = "localhost/tremor-runner:ci"
EXPERIMENT = "demo-in-cluster"
WORKFLOWS, LITMUS = "chaos-steps", "litmus"


@pytest.fixture(autouse=True)
def _ready() -> None:
    """The runs that an earlier test's approval has left would answer this one's request."""
    kubectl("-n", NS, "delete", f"{APPROVAL_PLURAL}.{api_group()}", "--all")
    kubectl("label", "namespace", DEMO, chaos_label(), "--overwrite")


def _example(name: str) -> list[dict[str, Any]]:
    text = (STEPS / name).read_text(encoding="utf-8")
    text = text.replace("ghcr.io/your-owner/tremor-runner:main", IMAGE)
    text = text.replace("your-owner", os.environ["TREMOR_OWNER"])
    return list(yaml.safe_load_all(text.replace("checkout-survives-pod-loss", EXPERIMENT)))


def _apply(*docs: dict[str, Any]) -> None:
    kubectl("apply", "-f", "-", stdin=yaml.safe_dump_all(docs))


def _get(namespace: str, kind: str, name: str = "") -> dict[str, Any]:
    out = kubectl("-n", namespace, "get", kind, *([name] if name else []), "-o", "json")
    found: dict[str, Any] = json.loads(out)
    return found


def _wait(done: Callable[[], Any], seconds: int, what: Callable[[], object]) -> Any:
    deadline = time.monotonic() + seconds
    while not (value := done()):
        assert time.monotonic() < deadline, what()
        time.sleep(1)
    return value


def _faults() -> set[str]:
    names = kubectl("-n", NS, "get", "configmaps", "-o", "name").split()
    return {name for name in names if "tremor-fault-" in name}


def _long_run(tmp_path: Path) -> tuple[str, Callable[[], None]]:
    """An approval to stop a run of, and a wait until that run has injected its fault."""
    approval = _on_demand(tmp_path, runs=2, duration="240s")
    # The entries of earlier runs stay for a while.
    before = _faults()

    def injected() -> None:
        _wait_for(approval, {"Running", *FINISHED}, seconds=120)
        _wait(lambda: _faults() - before, 120, lambda: _approval_status(approval))

    return approval, injected


def _was_stopped(approval: str, within: float) -> None:
    """The run ended early, soon after this is called, and put everything back."""
    since = time.monotonic()
    status = _wait_for(approval, {"Ready", *FINISHED}, seconds=150)
    detail = f"{status}\n{_logs(status.get('job'))}"
    assert time.monotonic() - since < within, detail
    run = status["runs"][0]
    assert run["runStatus"] == "aborted", detail
    assert run["restoreOk"] is True, detail
    assert "cancelled" in run["message"], detail


def _on_demand_that_fails(tmp_path: Path) -> str:
    """One of one pods goes, so the hypothesis is refuted."""
    host = "fragile.tremor-demo.svc.cluster.local"
    probe = {"name": "fragile-responds", "type": "http", "url": f"http://{host}/"}
    first = _start(
        tmp_path,
        signed=False,
        steadyState={
            "allowedHosts": [host],
            "intervalSeconds": 1,
            "probes": [{**probe, "expectStatus": 200, "timeoutSeconds": 1, "toleratedFailures": 0}],
        },
        blastRadius={"namespace": DEMO, "labelSelector": "app=fragile", "maxPods": 1},
        abortConditions=[{"probe": "fragile-responds", "consecutiveFailures": 2}],
    )
    kubectl("-n", NS, "delete", f"{APPROVAL_PLURAL}.{api_group()}", first)
    name = _approve(tmp_path / "experiment.yaml", "--on-demand-runs", "1", "--until", "2099-01-01")
    _wait_for(name, {"Ready"}, seconds=60)
    return name


# --- Chaos Mesh ---------------------------------------------------------------------------


@pytest.fixture
def workflow() -> Iterator[Callable[..., None]]:
    _apply(*_example("chaos-mesh/account.yaml"))

    def start(deadline: str = "10m") -> None:
        doc = _example("chaos-mesh/workflow.yaml")[0]
        doc["spec"]["templates"][0]["deadline"] = deadline
        _apply(doc)

    yield start
    kubectl("-n", WORKFLOWS, "delete", "workflow", "release-check", "--ignore-not-found")
    _wait(lambda: not _get(WORKFLOWS, "pods")["items"], 90, lambda: "the step's pod is still there")


def _branches() -> dict[str, str]:
    """Which way the Workflow went after the step, once it has."""
    for node in _get(WORKFLOWS, "workflownodes")["items"]:
        if node["spec"]["templateName"] == "tremor":
            listed = ((node.get("status") or {}).get("conditionalBranchesStatus") or {}).get(
                "branches"
            ) or []
            if listed and all(b["evaluationResult"] != "Unknown" for b in listed):
                return {b["target"]: b["evaluationResult"] for b in listed}
    return {}


def _workflow_state() -> str:
    logs = kubectl(
        "-n", WORKFLOWS, "logs", "-l", "chaos-mesh.org/workflow=release-check", check=False
    )
    return f"{json.dumps(_get(WORKFLOWS, 'workflownodes')['items'], indent=1)}\n{logs}"


@pytest.mark.parametrize("holds", [True, False])
def test_a_workflow_goes_on_as_the_verdict_says(
    tmp_path: Path, workflow: Callable[..., None], holds: bool
) -> None:
    approval = _on_demand(tmp_path, runs=1) if holds else _on_demand_that_fails(tmp_path)
    workflow()
    branches = _wait(_branches, 300, _workflow_state)
    want = {"held": str(holds), "not-held": str(not holds)}
    assert branches == want, _workflow_state()
    run = _wait_for(approval, FINISHED)["runs"][0]
    assert run["verdict"] == ("held" if holds else "refuted")
    assert run["request"]["requestedBy"].startswith(f"Chaos Mesh {WORKFLOWS}/tremor-")


@pytest.mark.parametrize("how", ["abort", "deadline", "delete"])
def test_stopping_the_workflow_stops_the_run(
    tmp_path: Path, workflow: Callable[..., None], how: str
) -> None:
    approval, injected = _long_run(tmp_path)
    workflow(deadline="90s" if how == "deadline" else "10m")
    injected()
    if how == "abort":
        abort = "workflow.chaos-mesh.org/abort=true"
        kubectl("-n", WORKFLOWS, "annotate", "workflow", "release-check", abort)
    elif how == "delete":
        kubectl("-n", WORKFLOWS, "delete", "workflow", "release-check", "--wait=false")
    _was_stopped(approval, within=120 if how == "deadline" else 60)


# --- LitmusChaos --------------------------------------------------------------------------


@pytest.fixture
def engine() -> Iterator[Callable[[], None]]:
    _apply(*_example("litmus/account.yaml"), *_example("litmus/experiment.yaml"))

    def start() -> None:
        kubectl("-n", LITMUS, "delete", "chaosengine", "release-check", "--ignore-not-found")
        _apply(*_example("litmus/engine.yaml"))

    yield start
    kubectl("-n", LITMUS, "delete", "chaosengine", "release-check", "--ignore-not-found")
    kubectl("-n", LITMUS, "delete", "chaosresults", "--all")


def _engine_verdict() -> str | None:
    """What Litmus itself says of the step, once it has finished with it."""
    status = _get(LITMUS, "chaosengine", "release-check").get("status") or {}
    if status.get("engineStatus") not in {"completed", "stopped"}:
        return None
    return str(status["experiments"][0]["verdict"])


def _result() -> dict[str, Any]:
    result = _get(LITMUS, "chaosresult", "release-check-tremor-step")
    status: dict[str, Any] = result["status"]
    return status


def _litmus_state() -> str:
    logs = [
        kubectl("-n", LITMUS, "logs", "-l", label, "--tail=60", check=False)
        for label in ("app.kubernetes.io/component=chaos-runner", "name=tremor-step")
    ]
    return "\n".join(
        [kubectl("-n", LITMUS, "get", "chaosengines,chaosresults", "-o", "yaml"), *logs]
    )


def test_litmus_shows_the_verdict_of_the_run_and_never_an_old_one(
    tmp_path: Path, engine: Callable[[], None]
) -> None:
    approval = _on_demand(tmp_path, runs=1)
    engine()
    assert _wait(_engine_verdict, 300, _litmus_state) == "Pass", _litmus_state()
    result = _result()
    assert result["experimentStatus"]["phase"] == "Completed"
    assert result["experimentStatus"]["probeSuccessPercentage"] == "100"
    run = _approval_status(approval)["runs"][0]
    assert run["request"]["requestedBy"] == f"LitmusChaos {LITMUS}/release-check"

    # The approval is used up, so this one is refused. The ChaosResult still says Pass.
    engine()
    assert _wait(_engine_verdict, 120, _litmus_state) == "Error", _litmus_state()
    result = _result()
    assert "the only run" in result["experimentStatus"]["errorOutput"]["reason"]
    assert result["history"]["passedRuns"] == 1


def test_litmus_shows_a_refuted_hypothesis_as_a_failure(
    tmp_path: Path, engine: Callable[[], None]
) -> None:
    approval = _on_demand_that_fails(tmp_path)
    engine()
    assert _wait(_engine_verdict, 300, _litmus_state) == "Fail", _litmus_state()
    assert _wait_for(approval, FINISHED)["runs"][0]["verdict"] == "refuted"
    assert _result()["history"]["failedRuns"] == 1


def test_stopping_the_chaos_engine_stops_the_run(
    tmp_path: Path, engine: Callable[[], None]
) -> None:
    approval, injected = _long_run(tmp_path)
    engine()
    injected()
    stop = '{"spec": {"engineState": "stop"}}'
    kubectl("-n", LITMUS, "patch", "chaosengine", "release-check", "--type=merge", "-p", stop)
    _was_stopped(approval, within=60)
    verdict = _wait(_engine_verdict, 60, _litmus_state)
    assert verdict == "Stopped", _litmus_state()
    assert _result()["experimentStatus"]["verdict"] == "Stopped", _litmus_state()


# --- Harness ------------------------------------------------------------------------------


def _byoc_pod() -> dict[str, Any]:
    """COMMAND and ARGS as in docs/platform-steps.md, split on commas as Harness's docs say."""
    args = f"-m,tremor,request,{EXPERIMENT},--namespace,{NS},--requested-by,harness"
    container = {
        "name": "byoc",
        "image": IMAGE,
        "imagePullPolicy": "Never",
        "command": ["/usr/bin/python3.13"],
        "args": args.split(","),
        "env": [{"name": "TREMOR_OWNER", "value": os.environ["TREMOR_OWNER"]}],
    }
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "byoc", "namespace": DEMO},
        "spec": {
            "restartPolicy": "Never",
            "serviceAccountName": "chaos-step",
            "containers": [container],
        },
    }


@pytest.fixture
def byoc() -> Iterator[Callable[[], None]]:
    account = {"apiVersion": "v1", "kind": "ServiceAccount"}
    _apply({**account, "metadata": {"name": "chaos-step", "namespace": DEMO}})
    yield lambda: _apply(_byoc_pod())
    kubectl("-n", DEMO, "delete", "pod", "byoc", "--ignore-not-found")


def test_the_command_for_harness_and_the_probe_that_judges_it(
    tmp_path: Path, byoc: Callable[[], None]
) -> None:
    probe = "?require=held&maxAge=120"
    approval = _on_demand(tmp_path, runs=1)
    byoc()
    phase = _wait(
        lambda: {"Succeeded", "Failed"} & {_get(DEMO, "pod", "byoc")["status"]["phase"]},
        300,
        lambda: kubectl("-n", DEMO, "logs", "byoc", check=False),
    )
    assert phase == {"Succeeded"}, kubectl("-n", DEMO, "logs", "byoc", check=False)
    assert _poll_verdict(probe)[0] == 200, _approval_status(approval)


def test_deleting_the_pod_of_a_harness_step_stops_the_run(
    tmp_path: Path, byoc: Callable[[], None]
) -> None:
    approval, injected = _long_run(tmp_path)
    byoc()
    injected()
    kubectl("-n", DEMO, "delete", "pod", "byoc", "--wait=false")
    _was_stopped(approval, within=60)
    assert _poll_verdict("?require=held&maxAge=120")[0] == 503
