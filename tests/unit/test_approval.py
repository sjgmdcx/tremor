from __future__ import annotations

import json
from pathlib import Path

import pytest

from tremor import cli
from tremor.approval import (
    ApprovalError,
    file_hash,
    read_approval,
    require_approval,
    write_approval,
)

from .fakes import FakeClock, FakeEngine, FakeProber


@pytest.fixture(autouse=True)
def _fake_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    monkeypatch.setattr(cli, "build_engine", lambda *_: FakeEngine())
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())


def test_file_hash_is_sha256_of_the_bytes(tmp_path: Path) -> None:
    f = tmp_path / "x.yaml"
    f.write_bytes(b"abc")
    assert file_hash(f) == "sha256:ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_approval_round_trip(experiment_file: Path, tmp_path: Path) -> None:
    path = write_approval(experiment_file, tmp_path / "ap", approved_by="simon", note="reviewed")
    rec = read_approval(path)

    assert rec.file_hash == file_hash(experiment_file)
    assert rec.approved_by == "simon"
    assert rec.note == "reviewed"
    assert rec.experiment == "demo-survives-pod-loss"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schemaVersion"] == 1
    assert data["fileHash"].startswith("sha256:")


def test_blank_approver_refused(experiment_file: Path, tmp_path: Path) -> None:
    with pytest.raises(ApprovalError, match="approver"):
        write_approval(experiment_file, tmp_path, approved_by="  ")


def test_cannot_approve_an_invalid_experiment(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("kind: Experiment\n", encoding="utf-8")
    with pytest.raises(ApprovalError, match="invalid"):
        write_approval(bad, tmp_path / "ap", approved_by="simon")


def test_require_approval_missing(experiment_file: Path, tmp_path: Path) -> None:
    with pytest.raises(ApprovalError, match="no approval"):
        require_approval(experiment_file, tmp_path / "ap")


def test_require_approval_rejects_a_changed_file(experiment_file: Path, tmp_path: Path) -> None:
    write_approval(experiment_file, tmp_path / "ap", approved_by="simon")
    experiment_file.write_text(
        experiment_file.read_text(encoding="utf-8").replace("maxPods: 1", "maxPods: 2"),
        encoding="utf-8",
    )
    with pytest.raises(ApprovalError, match="changed since it was approved"):
        require_approval(experiment_file, tmp_path / "ap")


def test_require_approval_returns_record(experiment_file: Path, tmp_path: Path) -> None:
    write_approval(experiment_file, tmp_path / "ap", approved_by="simon")
    assert require_approval(experiment_file, tmp_path / "ap").approved_by == "simon"


def test_corrupt_approval_is_an_error(experiment_file: Path, tmp_path: Path) -> None:
    path = write_approval(experiment_file, tmp_path / "ap", approved_by="simon")
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ApprovalError, match="unreadable"):
        require_approval(experiment_file, tmp_path / "ap")


# --- CLI ----------------------------------------------------------------------


def test_plan_json_describes_the_run_without_a_cluster(
    experiment_file: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_cluster(*_: object, **__: object) -> None:
        raise AssertionError("plan must not touch a cluster")

    monkeypatch.setattr(cli, "build_engine", no_cluster)

    assert cli.main(["plan", str(experiment_file), "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)

    assert plan["schemaVersion"] == 1
    assert plan["experiment"] == "demo-survives-pod-loss"
    assert plan["fileHash"] == file_hash(experiment_file)
    assert plan["fault"] == "pod-delete"
    assert plan["blastRadius"] == {
        "namespace": "tremor-demo",
        "labelSelector": "app=demo",
        "workloadRef": None,
        "optInLabel": None,
        "excludeLabels": [],
        "percent": None,
        "maxPods": 1,
        "podDisruptionBudgets": "respect",
    }
    assert plan["durationSeconds"] == 30
    assert plan["probeHosts"] == ["127.0.0.1", "prometheus.monitoring"]
    assert plan["abortConditions"] == [{"probe": "demo-responds", "consecutiveFailures": 2}]
    assert plan["approved"] is False


def test_plan_reports_existing_approval(
    experiment_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ap = tmp_path / "ap"
    cli.main(["approve", str(experiment_file), "--by", "simon", "--approvals-dir", str(ap)])
    capsys.readouterr()

    cli.main(["plan", str(experiment_file), "--json", "--approvals-dir", str(ap)])
    plan = json.loads(capsys.readouterr().out)

    assert plan["approved"] is True
    assert plan["approvedBy"] == "simon"


def test_plan_invalid_file_exits_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("kind: Experiment\n", encoding="utf-8")
    assert cli.main(["plan", str(bad), "--json"]) == 2


def test_approve_writes_a_record_and_prints_json(
    experiment_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ap = tmp_path / "ap"
    code = cli.main(
        ["approve", str(experiment_file), "--by", "simon", "--approvals-dir", str(ap), "--json"]
    )
    out = json.loads(capsys.readouterr().out)

    assert code == 0
    assert out["approvedBy"] == "simon"
    assert Path(out["path"]).exists()


def test_run_approved_refuses_without_approval(
    experiment_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main(
        ["run", str(experiment_file), "--approved", "--yes",
         "--approvals-dir", str(tmp_path / "ap"), "--report-dir", str(tmp_path / "r")]
    )  # fmt: skip

    assert code == 2
    assert "no approval" in capsys.readouterr().err
    assert not list((tmp_path / "r").rglob("report.json"))


def test_run_approved_refuses_an_edited_file(experiment_file: Path, tmp_path: Path) -> None:
    ap = tmp_path / "ap"
    cli.main(["approve", str(experiment_file), "--by", "simon", "--approvals-dir", str(ap)])
    experiment_file.write_text(
        experiment_file.read_text(encoding="utf-8") + "# edited\n", encoding="utf-8"
    )

    code = cli.main(
        ["run", str(experiment_file), "--approved", "--yes", "--approvals-dir", str(ap),
         "--report-dir", str(tmp_path / "r")]
    )  # fmt: skip

    assert code == 2
    assert not list((tmp_path / "r").rglob("report.json"))


def test_run_approved_runs_and_records_the_approval(
    experiment_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ap = tmp_path / "ap"
    out = tmp_path / "r"
    cli.main(["approve", str(experiment_file), "--by", "simon", "--approvals-dir", str(ap)])
    capsys.readouterr()

    code = cli.main(
        ["run", str(experiment_file), "--approved", "--yes", "--approvals-dir", str(ap),
         "--report-dir", str(out), "--json"]
    )  # fmt: skip
    summary = json.loads(capsys.readouterr().out)
    report = json.loads(next(out.rglob("report.json")).read_text(encoding="utf-8"))

    assert code == 0
    assert summary["status"] == "completed"
    assert summary["verdict"] == "held"
    assert summary["reportJson"].endswith("report.json")
    assert report["fileHash"] == file_hash(experiment_file)
    assert report["approvedBy"] == "simon"


def test_run_without_approved_flag_still_works_and_hashes_the_file(
    experiment_file: Path, tmp_path: Path
) -> None:
    out = tmp_path / "r"
    assert cli.main(["run", str(experiment_file), "--yes", "--report-dir", str(out)]) == 0
    report = json.loads(next(out.rglob("report.json")).read_text(encoding="utf-8"))
    assert report["fileHash"] == file_hash(experiment_file)
    assert report["approvedBy"] is None
