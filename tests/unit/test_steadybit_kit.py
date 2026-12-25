"""The extension against Steadybit's own test client and published schemas.

Needs Go: `make actionkit-check` builds the client and runs this.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from tremor.steadybit import Extension, ServerSettings, make_server

from . import actionkit
from .steadybit_fakes import NS, FakeCluster, experiment
from .test_mcp_http import _serving
from .test_steadybit import HELD, REFUSED, REFUTED, RUNNING, STOPPED

pytestmark = pytest.mark.skipif(
    not actionkit.BINARY, reason="needs the Go client: make actionkit-check"
)


def _drive(cluster: FakeCluster, *args: str) -> dict[str, Any]:
    extension = Extension(cluster, namespace=NS, cluster_name="prod-eu")
    with _serving(make_server(extension, ServerSettings(port=0))) as port:
        return actionkit.finish(actionkit.start(f"http://127.0.0.1:{port}", *args), timeout=60)


def test_every_definition_matches_the_published_schemas() -> None:
    result = _drive(FakeCluster(experiment()), "check")
    assert result["passed"], result
    assert result["targets"]["demo"]["tremor.namespace"] == [NS]


def test_a_step_ends_as_the_run_did() -> None:
    """All at once, as the agent waits five seconds before it first asks how a step is going."""
    ends = {None: HELD, "[failed]": REFUTED, "[errored]": STOPPED, "[errored] ": REFUSED}

    def drive(end: dict[str, Any]) -> tuple[FakeCluster, dict[str, Any]]:
        cluster = FakeCluster(experiment())
        cluster.answer = end
        return cluster, _drive(cluster, "run", "demo")

    with ThreadPoolExecutor() as pool:
        results = list(pool.map(drive, ends.values()))
    for said, (cluster, result) in zip(ends, results, strict=True):
        assert result["prepared"], result
        assert result["passed"] is (said is None), result
        if said is not None:
            assert said.strip() in result["error"]
        (request,) = cluster.requests.values()
        assert request["spec"]["requestedBy"] == "steadybit ADM-1/7"
        assert "cancel" not in request["spec"]


def test_a_cancelled_step_cancels_the_run() -> None:
    cluster = FakeCluster(experiment())
    cluster.answer = RUNNING
    cluster.after_cancel = STOPPED
    result = _drive(cluster, "run", "demo", "10m", "6s")
    assert result["passed"], result  # a cancelled step is not an error
    (request,) = cluster.requests.values()
    assert request["spec"]["cancel"] is True


def test_a_restore_that_outlasts_one_stop_call_is_reported() -> None:
    cluster = FakeCluster(experiment())
    cluster.answer = RUNNING
    result = _drive(cluster, "run", "demo", "10m", "1s")
    assert "still stopping" in result["error"]


def test_a_step_that_cannot_run_is_refused_before_it_starts() -> None:
    cluster = FakeCluster(experiment())
    result = _drive(cluster, "run", "demo", "1m")
    assert not result["prepared"]
    assert "180s" in result["error"]
    assert cluster.requests == {}
