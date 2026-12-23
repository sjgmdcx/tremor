"""Kubernetes probes from the command line: the plan, and which cluster they read."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from tremor import cli, kubeprobes
from tremor.kubeprobes import Apis

from .fakes import FakeClock, FakeEngine

UID = "3f1c2a34-9b1d-4a53-8a70-0f6f3d1f6f10"


class Cluster:
    """A demo Deployment whose available replicas are read from ``available``."""

    def __init__(self) -> None:
        self.available = 3
        self.contexts: list[str | None] = []

    def connect(self, context: str | None) -> Apis:
        self.contexts.append(context)
        return Apis(core=None, apps=self, policy=None)

    def read_namespaced_deployment(self, name: str, namespace: str, **_: Any) -> SimpleNamespace:
        assert (name, namespace) == ("demo", "tremor-demo")
        return SimpleNamespace(
            spec=SimpleNamespace(replicas=3),
            status=SimpleNamespace(available_replicas=self.available),
        )


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> Cluster:
    fake, clock = Cluster(), FakeClock()
    monkeypatch.setattr(kubeprobes, "connect", fake.connect)
    monkeypatch.setattr(cli, "read_cluster_uid", lambda _: UID)
    monkeypatch.setattr(cli, "current_context", lambda: "kind-current")
    monkeypatch.setattr(cli, "build_engine", lambda *_: FakeEngine())
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    return fake


@pytest.fixture
def exp_file(tmp_path: Path, valid_yaml: str) -> Path:
    data = yaml.safe_load(valid_yaml)
    data["steadyState"] = {
        "probes": [
            {
                "name": "enough-replicas",
                "type": "kubernetes",
                "check": "available-replicas",
                "workload": {"kind": "Deployment", "name": "demo"},
                "comparator": ">=",
                "threshold": 2,
            }
        ]
    }
    data["abortConditions"] = []
    path = tmp_path / "exp.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _report(out: Path) -> dict[str, Any]:
    (path,) = out.rglob("report.json")
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def test_plan_says_what_the_probe_reads(exp_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["plan", str(exp_file), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["probes"] == [
        {
            "name": "enough-replicas",
            "type": "kubernetes",
            "reads": "available replicas of deployment/demo >= 2",
            "namespace": "tremor-demo",
        }
    ]
    cli.main(["plan", str(exp_file)])
    assert "reads:       available replicas of deployment/demo >= 2" in capsys.readouterr().out


def test_a_run_reads_the_cluster_it_injects_into(
    exp_file: Path, tmp_path: Path, cluster: Cluster
) -> None:
    out = tmp_path / "reports"
    # Nothing listens for the ledger or the kill switch here, so a dry run is enough.
    args = ["run", str(exp_file), "--context", "kind-x", "--yes", "--dry-run"]
    assert cli.main([*args, "--report-dir", str(out)]) == 0
    assert cluster.contexts == ["kind-x"]
    (check,) = _report(out)["probeResults"]
    assert check["detail"] == "value 3 >= 2 (3 replicas wanted)"


@pytest.mark.parametrize(
    ("extra", "reached", "recorded"),
    [([], None, "kind-current"), (["--context", "kind-x"], "kind-x", "kind-x")],
)
def test_observe_reads_and_records_its_cluster(
    exp_file: Path,
    tmp_path: Path,
    cluster: Cluster,
    extra: list[str],
    reached: str | None,
    recorded: str,
) -> None:
    out = tmp_path / "reports"
    assert cli.main(["observe", str(exp_file), "--report-dir", str(out), *extra]) == 0
    assert cluster.contexts == [reached]
    report = _report(out)
    assert (report["context"], report["clusterUid"]) == (recorded, UID)


def test_observe_without_such_a_probe_never_contacts_a_cluster(
    experiment_file: Path, tmp_path: Path, cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .fakes import FakeProber

    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    out = tmp_path / "reports"
    assert cli.main(["observe", str(experiment_file), "--report-dir", str(out)]) == 0
    report = _report(out)
    assert (report["context"], report["clusterUid"]) == (None, None)
