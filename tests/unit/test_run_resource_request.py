"""What a run Job checks about the run request it answers, and what it does when that ends."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli, run_resource
from tremor.engines.registry import EngineRequest, EngineSpec
from tremor.ledger import Ledger
from tremor.resources import run_request_manifest, to_manifest

from .fakes import FakeClock, FakeEngine, FakeProber
from .freezes import use_config
from .ledger_fakes import MemoryStore
from .runner_fakes import FakeCluster
from .signers import approvals_yaml, signed_approval

NS = "tremor-system"
EXP = "demo-survives-pod-loss"
JOB = "tremor-demo-survives-pod-loss-0123456789"


class BeatingCluster(FakeCluster):
    """Somebody updates the request's heartbeat every 10 seconds, until they stop."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__()
        self.clock = clock
        self.silent_from = 1e9
        self.cancel_at = 1e9

    def get_run_request(self, namespace: str, name: str) -> dict[str, Any] | None:
        obj = super().get_run_request(namespace, name)
        if obj is not None:
            beat = int(min(self.clock.now, self.silent_from) // 10)
            at = datetime(2026, 12, 24, tzinfo=timezone.utc) + timedelta(seconds=beat)
            obj["spec"]["heartbeatAt"] = at.isoformat()
            if self.clock.now >= self.cancel_at:
                obj["spec"]["cancel"] = True
        return obj


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def manifest(valid_yaml: str) -> dict[str, Any]:
    return to_manifest(yaml.safe_load(valid_yaml), namespace=NS)


def _until(days: int = 30) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def cluster(clock: FakeClock, manifest: dict[str, Any]) -> BeatingCluster:
    c = BeatingCluster(clock)
    c.add_experiment(manifest)
    limits = {"maxRuns": 3, "until": _until()}
    c.add_approval(signed_approval(manifest, "standing", namespace=NS, on_demand=limits))
    c.add_run_request(
        run_request_manifest(EXP, name="ask-1", namespace=NS, requested_by="steadybit")
    )
    c.approvals["standing"]["status"] = {
        "phase": "Starting",
        "job": JOB,
        "request": {"name": "ask-1", "uid": c.run_requests["ask-1"]["metadata"]["uid"]},
        "onDemand": {"runsUsed": 1},
    }
    return c


@pytest.fixture(autouse=True)
def engine(
    cluster: BeatingCluster, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> FakeEngine:
    use_config(tmp_path, monkeypatch, approvals_yaml())
    fake = FakeEngine()

    def build_engine(request: EngineRequest, spec: EngineSpec) -> object:
        return fake

    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    monkeypatch.setattr(cli, "build_engine", build_engine)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    monkeypatch.setattr(
        cli, "_ledger_preflight", lambda *_: Ledger(MemoryStore(), heartbeat_seconds=1)
    )
    monkeypatch.setattr(run_resource, "build_cluster_api", lambda: (cluster, cluster.leases))
    monkeypatch.setattr(run_resource, "DEFAULT_REPORT_DIR", str(tmp_path / "reports"))
    return fake


def _run(tmp_path: Path, request: str | None = "ask-1") -> tuple[int, dict[str, Any]]:
    log = tmp_path / "termination-log"
    args = ["run-resource", EXP, "--approval", "standing", "--job-name", JOB]
    args += ["--namespace", NS, "--termination-log", str(log)]
    code = cli.main(args if request is None else [*args, "--request", request])
    return code, json.loads(log.read_text(encoding="utf-8"))


def _refused(tmp_path: Path, engine: FakeEngine, why: str, request: str | None = "ask-1") -> None:
    code, summary = _run(tmp_path, request)
    assert code == 2
    assert why in summary["refused"]
    assert not any(c.startswith("inject") for c in engine.calls)


def test_a_requested_run_happens_and_the_report_says_who_asked(
    cluster: BeatingCluster, engine: FakeEngine, tmp_path: Path
) -> None:
    code, summary = _run(tmp_path)
    assert code == 0
    assert summary["verdict"] == "held"
    report = json.loads(Path(summary["reportJson"]).read_text(encoding="utf-8"))
    assert report["approvedBy"] == "alice"
    assert "run request ask-1 by steadybit" in report["startedBy"]


def test_nothing_is_injected_while_nobody_is_there(
    cluster: BeatingCluster, engine: FakeEngine, tmp_path: Path
) -> None:
    cluster.silent_from = 0
    _refused(tmp_path, engine, "heartbeatAt")
    assert cluster.leases.objects == {}


def test_a_requester_that_dies_stops_the_fault(
    cluster: BeatingCluster, engine: FakeEngine, manifest: dict[str, Any], tmp_path: Path
) -> None:
    cluster.run_requests["ask-1"]["spec"]["heartbeatSeconds"] = 15
    cluster.silent_from = 20
    code, summary = _run(tmp_path)
    assert code == 1
    assert summary["abortCause"] == "cancelled"
    assert summary["verdict"] == "inconclusive"
    assert summary["restoreOk"] is True
    assert "restore" in engine.calls


def test_cancelling_stops_the_fault(
    cluster: BeatingCluster, engine: FakeEngine, tmp_path: Path
) -> None:
    cluster.cancel_at = 20
    _, summary = _run(tmp_path)
    assert summary["abortCause"] == "cancelled"
    assert "restore" in engine.calls


def test_an_on_demand_approval_runs_only_for_a_request(engine: FakeEngine, tmp_path: Path) -> None:
    _refused(tmp_path, engine, "only for run requests", request=None)


def test_an_approval_of_one_run_answers_no_request(
    cluster: BeatingCluster, manifest: dict[str, Any], engine: FakeEngine, tmp_path: Path
) -> None:
    status = cluster.approvals["standing"]["status"]
    cluster.add_approval(signed_approval(manifest, "standing", namespace=NS))
    cluster.approvals["standing"]["status"] = status
    _refused(tmp_path, engine, "not for on-demand runs")


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"request": {"name": "ask-2", "uid": "x"}}, "not started for run request"),
        ({"request": {"name": "ask-1", "uid": "an-earlier-one"}}, "not started for run request"),
        ({"request": None}, "not started for run request"),
        ({"onDemand": {"runsUsed": 4}}, "more than the 3"),
        ({"onDemand": None}, "more than the 3"),
    ],
)
def test_the_job_checks_what_the_runner_recorded(
    cluster: BeatingCluster,
    engine: FakeEngine,
    tmp_path: Path,
    change: dict[str, Any],
    why: str,
) -> None:
    cluster.approvals["standing"]["status"].update(change)
    _refused(tmp_path, engine, why)


def test_a_request_for_another_experiment_is_refused(
    cluster: BeatingCluster, engine: FakeEngine, tmp_path: Path
) -> None:
    cluster.run_requests["ask-1"]["spec"]["experiment"] = "other"
    _refused(tmp_path, engine, "asks for 'other'")


def test_a_deleted_request_is_refused(
    cluster: BeatingCluster, engine: FakeEngine, tmp_path: Path
) -> None:
    cluster.run_requests.clear()
    _refused(tmp_path, engine, "no ExperimentRunRequest")


def test_an_approval_that_ended_is_refused(
    cluster: BeatingCluster, manifest: dict[str, Any], engine: FakeEngine, tmp_path: Path
) -> None:
    status = cluster.approvals["standing"]["status"]
    limits = {"maxRuns": 3, "until": _until(-1)}
    cluster.add_approval(signed_approval(manifest, "standing", namespace=NS, on_demand=limits))
    cluster.approvals["standing"]["status"] = status
    _refused(tmp_path, engine, "ended on")
