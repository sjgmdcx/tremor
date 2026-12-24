"""What the plan, the prompt, the report and the run say about the blast radius."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.engines.base import Engine
from tremor.engines.kubernetes import KubernetesEngine

from .fakes import FakeClock, FakeCoreV1Api, FakePolicyApi, FakeProber, make_budget
from .ledger_fakes import MemoryStore
from .workload_fakes import FakeAppsApi, make_workload

RICH = {
    "labelSelector": None,
    "workloadRef": {"kind": "Deployment", "name": "demo"},
    "excludeLabels": ["tier=canary"],
    "percent": 50,
    "maxPods": 4,
    "podDisruptionBudgets": "ignore",
}


def _file(tmp_path: Path, valid_yaml: str, radius: dict[str, Any]) -> str:
    data = yaml.safe_load(valid_yaml)
    merged = {**data["blastRadius"], **radius}
    data["blastRadius"] = {k: v for k, v in merged.items() if v is not None}
    path = tmp_path / "exp.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return str(path)


@pytest.fixture
def policy(monkeypatch: pytest.MonkeyPatch) -> FakePolicyApi:
    core, clock, budgets = FakeCoreV1Api(pods=[], match_labels=True), FakeClock(), FakePolicyApi()
    apps = FakeAppsApi(core=core)
    apps.add("deployment", make_workload(replicas=4))

    def build(context: str | None, name: str = "kubernetes") -> Engine:
        return KubernetesEngine(
            core,
            random.Random(1),
            apps_v1=apps,
            policy_v1=budgets,
            sleep=clock.sleep,
            clock=clock,
        )

    monkeypatch.setattr(cli, "build_engine", build)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    return budgets


def test_the_plan_shows_an_approver_everything_that_widens_or_narrows_it(
    tmp_path: Path, valid_yaml: str, capsys: pytest.CaptureFixture[str]
) -> None:
    radius = {**RICH, "optInLabel": "chaos=allowed"}
    path = _file(tmp_path, valid_yaml, radius)
    assert cli.main(["plan", path]) == 0
    assert (
        "50% of the pods of deployment/demo and labelled chaos=allowed and not labelled "
        "tier=canary (at most 4), ignoring PodDisruptionBudgets"
    ) in capsys.readouterr().out
    assert cli.main(["plan", path, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["blastRadius"] == {
        "namespace": "tremor-demo",
        **radius,
    }


def test_a_dry_run_is_refused_when_the_run_would_break_a_budget(
    tmp_path: Path, valid_yaml: str, policy: FakePolicyApi, capsys: pytest.CaptureFixture[str]
) -> None:
    policy.budgets = [make_budget(allowed=0)]
    path = _file(tmp_path, valid_yaml, {})
    code = cli.main(["run", path, "--dry-run", "--json", "--report-dir", str(tmp_path / "r")])
    summary = json.loads(capsys.readouterr().out)
    assert code == 1
    assert summary["status"] == "failed"
    assert "PodDisruptionBudget 'demo'" in summary["error"]


def test_a_refused_run_leaves_nothing_to_recover(
    tmp_path: Path,
    valid_yaml: str,
    policy: FakePolicyApi,
    memory_ledger: MemoryStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    policy.budgets = [make_budget(allowed=0)]
    path = _file(tmp_path, valid_yaml, {})
    code = cli.main(["run", path, "--yes", "--json", "--report-dir", str(tmp_path / "r")])
    summary = json.loads(capsys.readouterr().out)
    assert (code, summary["verdict"], summary["ledgerState"]) == (1, "inconclusive", "closed")
    assert memory_ledger.entries == {}


def test_the_report_of_a_run_by_share_of_a_workload(
    tmp_path: Path, valid_yaml: str, policy: FakePolicyApi, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _file(tmp_path, valid_yaml, RICH)
    code = cli.main(["run", path, "--yes", "--json", "--report-dir", str(tmp_path / "r")])
    summary = json.loads(capsys.readouterr().out)
    report = json.loads(Path(summary["reportJson"]).read_text(encoding="utf-8"))
    assert report["before"]["labelSelector"] == "app=demo,tier!=canary"
    assert report["injection"]["details"]["percent"] == 50
    assert len(report["injection"]["targets"]) == 2
    assert (
        "| Blast radius | namespace `tremor-demo`, `deployment/demo`, not labelled "
        "`tier=canary`, 50% of the pods, max 4 pod(s), PodDisruptionBudgets ignored |"
    ) in Path(summary["reportMd"]).read_text(encoding="utf-8")
    assert code == 1  # the fake has no controller to bring the pods back
