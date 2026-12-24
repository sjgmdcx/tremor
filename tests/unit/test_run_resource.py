"""tremor run-resource: what a run Job does, checking its approval again first."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

from tremor import cli, run_resource
from tremor.engines.registry import EngineRequest, EngineSpec
from tremor.killswitch import HaltFlag
from tremor.kube import IN_CLUSTER
from tremor.lease import lease_name, try_acquire
from tremor.resources import approval_manifest, to_manifest
from tremor.sshsig import public_key_of

from .fakes import FakeClock, FakeEngine, FakeProber
from .freezes import frozen_today, use_config
from .runner_fakes import FakeCluster
from .signers import ALICE, MALLORY, approvals_yaml, sign, signed_approval
from .verdict_fakes import FakeVerdictStore

NS = "tremor-system"
JOB = "tremor-demo-survives-pod-loss-0123456789"


@pytest.fixture
def manifest(valid_yaml: str) -> dict[str, Any]:
    return to_manifest(yaml.safe_load(valid_yaml), namespace=NS)


@pytest.fixture(autouse=True)
def _approvers(_no_user_tool_config: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    use_config(tmp_path, monkeypatch, approvals_yaml())


@pytest.fixture
def cluster(manifest: dict[str, Any]) -> FakeCluster:
    c = FakeCluster()
    c.add_experiment(manifest)
    approval = signed_approval(manifest, "run-1", namespace=NS)
    approval["status"] = {"phase": "Starting", "job": JOB}
    c.add_approval(approval)
    return c


@pytest.fixture
def engine(cluster: FakeCluster, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    seen: dict[str, Any] = {"engine": FakeEngine(), "contexts": []}

    def build_engine(request: EngineRequest, spec: EngineSpec) -> object:
        seen["contexts"].append(request.context)
        seen["engine_name"] = spec.name
        return seen["engine"]

    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    monkeypatch.setattr(cli, "build_engine", build_engine)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    from tremor.ledger import Ledger

    from .ledger_fakes import MemoryStore

    monkeypatch.setattr(
        cli,
        "_ledger_preflight",
        lambda context, namespace, config: Ledger(MemoryStore(), heartbeat_seconds=1),
    )
    monkeypatch.setattr(run_resource, "build_cluster_api", lambda: (cluster, cluster.leases))
    monkeypatch.setattr(run_resource, "DEFAULT_REPORT_DIR", str(tmp_path / "reports"))
    return seen


def _run(tmp_path: Path, *extra: str) -> tuple[int, dict[str, Any]]:
    log = tmp_path / "termination-log"
    code = cli.main(
        [
            "run-resource",
            "demo-survives-pod-loss",
            "--approval",
            "run-1",
            "--job-name",
            JOB,
            "--namespace",
            NS,
            "--termination-log",
            str(log),
            *extra,
        ]
    )
    return code, json.loads(log.read_text(encoding="utf-8"))


def test_approved_run_happens_in_cluster(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    code, summary = _run(tmp_path)
    assert code == 0
    assert summary["verdict"] == "held"
    assert summary["status"] == "completed"
    assert summary["runId"]
    assert engine["contexts"] == [IN_CLUSTER]
    assert "inject(dry_run=False)" in engine["engine"].calls
    report = json.loads(Path(summary["reportJson"]).read_text(encoding="utf-8"))
    assert report["approvedBy"] == "alice"
    assert report["fileHash"] == cluster.approvals["run-1"]["spec"]["specHash"]
    assert report["context"] == IN_CLUSTER


def test_termination_message_fits_the_kubelet_limit(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    _run(tmp_path)
    assert len((tmp_path / "termination-log").read_bytes()) <= 4096


def test_blast_radius_lease_is_released_after_the_run(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    _run(tmp_path)
    assert cluster.leases.objects == {}


def test_held_blast_radius_is_refused(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    try_acquire(
        cluster.leases,
        NS,
        lease_name("namespace/tremor-demo"),
        holder="someone-else",
        duration_seconds=600,
        now=datetime.now(timezone.utc),
    )
    code, summary = _run(tmp_path)
    assert code == 2
    assert "someone-else" in summary["refused"]
    assert not any(c.startswith("inject") for c in engine["engine"].calls)


def _refused(tmp_path: Path, engine: dict[str, Any], expect: str) -> None:
    code, summary = _run(tmp_path)
    assert code == 2
    assert expect in summary["refused"]
    assert not any(c.startswith("inject") for c in engine["engine"].calls)


def test_changed_spec_is_refused(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    cluster.experiments["demo-survives-pod-loss"]["spec"]["duration"] = "45s"
    _refused(tmp_path, engine, "changed since it was approved")


def test_approval_for_another_job_is_refused(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    cluster.approvals["run-1"]["status"]["job"] = "tremor-someone-else"
    _refused(tmp_path, engine, "was not started for this approval")


def test_approval_for_another_experiment_is_refused(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    cluster.approvals["run-1"]["spec"]["experiment"] = "other"
    _refused(tmp_path, engine, "approves 'other'")


def test_missing_approval_is_refused(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    del cluster.approvals["run-1"]
    _refused(tmp_path, engine, "no ExperimentApproval")


def test_missing_experiment_is_refused(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    del cluster.experiments["demo-survives-pod-loss"]
    _refused(tmp_path, engine, "no Experiment")


def test_invalid_experiment_is_refused(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    cluster.experiments["demo-survives-pod-loss"]["spec"]["blastRadius"]["maxPods"] = 99
    _refused(tmp_path, engine, "invalid")


def test_approver_off_the_list_is_refused(
    cluster: FakeCluster,
    engine: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("approvals:\n  approvers: [bob]\n", encoding="utf-8")
    config.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(config))
    _refused(tmp_path, engine, "approvers")


def _replace_approval(cluster: FakeCluster, doc: dict[str, Any]) -> None:
    doc["status"] = {"phase": "Starting", "job": JOB}
    del cluster.approvals["run-1"]
    cluster.add_approval(doc)


def test_a_name_without_a_signature_is_refused(
    cluster: FakeCluster, manifest: dict[str, Any], engine: dict[str, Any], tmp_path: Path
) -> None:
    doc = approval_manifest(manifest, approval_name="run-1", approved_by="alice", namespace=NS)
    _replace_approval(cluster, doc)
    _refused(tmp_path, engine, "not signed")


def test_a_forged_signature_is_refused(
    cluster: FakeCluster, manifest: dict[str, Any], engine: dict[str, Any], tmp_path: Path
) -> None:
    doc = approval_manifest(manifest, approval_name="run-1", approved_by="alice", namespace=NS)
    _replace_approval(cluster, sign(doc, "alice", key=MALLORY))
    _refused(tmp_path, engine, "none of alice's keys")


def test_nobody_can_approve_until_the_config_lists_approvers(
    cluster: FakeCluster,
    engine: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_config(tmp_path, monkeypatch, "")
    _refused(tmp_path, engine, "approvals.approvers")


def test_the_job_applies_the_four_eyes_rule_itself(
    cluster: FakeCluster,
    manifest: dict[str, Any],
    engine: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_config(tmp_path, monkeypatch, approvals_yaml(fourEyes=True))
    _refused(tmp_path, engine, "second approver")
    _replace_approval(cluster, signed_approval(manifest, "run-1", "alice", "bob", namespace=NS))
    code, summary = _run(tmp_path)
    assert code == 0
    report = json.loads(Path(summary["reportJson"]).read_text(encoding="utf-8"))
    assert report["approvedBy"] == "alice, bob"
    assert [s["approver"] for s in report["approvalSignatures"]] == ["alice", "bob"]


def test_the_report_says_how_the_approver_was_authenticated(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    _, summary = _run(tmp_path)
    report = json.loads(Path(summary["reportJson"]).read_text(encoding="utf-8"))
    (signature,) = report["approvalSignatures"]
    assert signature["method"] == "ssh"
    assert signature["keyFingerprint"] == public_key_of(ALICE).fingerprint
    text = Path(summary["reportMd"]).read_text(encoding="utf-8")
    assert f"SSH key {public_key_of(ALICE).fingerprint}" in text


def test_engine_comes_from_the_tool_config(
    cluster: FakeCluster,
    engine: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(approvals_yaml() + "runner:\n  engine: chaos-mesh\n", encoding="utf-8")
    config.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(config))
    code, _ = _run(tmp_path)
    assert code == 0
    assert engine["engine_name"] == "chaos-mesh"


def test_refuted_run_still_reports_a_verdict(
    cluster: FakeCluster,
    engine: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli, "build_prober", lambda *_: FakeProber(script={"demo-responds": [False, False, False]})
    )
    code, summary = _run(tmp_path)
    assert code == 1
    assert summary["verdict"] in {"refuted", "inconclusive"}
    assert "refused" not in summary


def test_a_job_refuses_while_the_kill_switch_is_on(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    cluster.halt = HaltFlag(reason="incident", by="alice")
    _refused(tmp_path, engine, "incident")
    assert cluster.leases.objects == {}


def test_a_job_refuses_when_the_kill_switch_cannot_be_read(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    cluster.fail_read_halt = True
    _refused(tmp_path, engine, "API server unavailable")


# --- report handoff ---------------------------------------------------------------------


@pytest.fixture
def volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    config = tmp_path / "config.yaml"
    config.write_text(
        approvals_yaml() + "reports:\n  volume: {claim: tremor-reports}\n", encoding="utf-8"
    )
    config.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(config))
    root = tmp_path / "volume"
    root.mkdir()
    monkeypatch.setattr(run_resource, "VOLUME_DIR", str(root))
    return root


def test_full_report_outlives_the_pod(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path, volume: Path
) -> None:
    code, summary = _run(tmp_path)
    assert code == 0
    (stored,) = volume.glob("demo-survives-pod-loss/*/report.json")
    assert stored.read_bytes() == Path(summary["reportJson"]).read_bytes()
    assert (stored.parent / "report.md").is_file()
    assert summary["reports"] == [
        {
            "store": "volume",
            "delivered": True,
            "location": f"pvc/tremor-reports/demo-survives-pod-loss/{stored.parent.name}",
        }
    ]


def test_run_with_nowhere_to_put_its_report_is_refused_before_the_fault(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path, volume: Path
) -> None:
    volume.rmdir()
    _refused(tmp_path, engine, "not mounted")
    assert cluster.leases.objects == {}


def test_failed_handoff_keeps_the_verdict_and_says_so(
    cluster: FakeCluster,
    engine: dict[str, Any],
    tmp_path: Path,
    volume: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def put(self: object, report: object) -> str:
        # The outcome is already on record, in case the pod dies during the hand-off.
        early = json.loads((tmp_path / "termination-log").read_text(encoding="utf-8"))
        assert early["verdict"] == "held"
        raise OSError("volume went away")

    monkeypatch.setattr("tremor.handoff.VolumeStore.put", put)
    code, summary = _run(tmp_path)
    assert code == 0
    assert summary["verdict"] == "held"
    assert summary["reports"] == [
        {"store": "volume", "delivered": False, "error": "volume went away"}
    ]


def test_report_location_survives_a_shortened_termination_message(tmp_path: Path) -> None:
    log = tmp_path / "log"
    reports = [{"store": "volume", "delivered": True, "location": "pvc/r/demo/run"}]
    run_resource._write_termination(
        log, {"verdict": "held", "status": "completed", "error": "x" * 5000, "reports": reports}
    )
    assert json.loads(log.read_text(encoding="utf-8"))["reports"] == reports
    assert len(log.read_bytes()) <= 4096


def test_no_store_means_no_reports_field(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    _, summary = _run(tmp_path)
    assert "reports" not in summary


def test_the_outcome_carries_what_the_runner_counts(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path
) -> None:
    _, summary = _run(tmp_path)
    assert summary["restoreOk"] is True
    assert summary["restoreSeconds"] == 3.0
    assert summary["abortCause"] is None


def test_a_shortened_outcome_keeps_what_the_runner_counts(tmp_path: Path) -> None:
    path = tmp_path / "log"
    summary = {
        "verdict": "refuted",
        "status": "aborted",
        "runId": "abc",
        "restoreOk": False,
        "restoreSeconds": 9.0,
        "abortCause": "probe",
        "error": "x" * 5000,
    }
    run_resource._write_termination(path, summary)
    kept = json.loads(path.read_text(encoding="utf-8"))
    assert kept == {k: v for k, v in summary.items() if k != "error"}


# --- change windows ---------------------------------------------------------------------


def test_a_job_refuses_outside_the_change_window(
    cluster: FakeCluster,
    engine: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_config(tmp_path, monkeypatch, frozen_today(approvals_yaml()))
    _refused(tmp_path, engine, "release-week")
    assert cluster.leases.objects == {}
    outcome = json.loads((tmp_path / "termination-log").read_text(encoding="utf-8"))
    assert outcome["refusal"]["by"] == "change-window"
    assert outcome["refusal"]["nextOpening"].endswith("Z")


def test_a_window_that_closes_during_the_checks_is_still_a_refusal(
    cluster: FakeCluster,
    engine: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_config(tmp_path, monkeypatch, frozen_today(approvals_yaml()))
    monkeypatch.setattr(run_resource, "refuse_now", lambda windows, exp: None)
    _refused(tmp_path, engine, "release-week")
    assert cluster.leases.objects == {}


# --- sinks ------------------------------------------------------------------------------

ALL_SINKS = """
sinks:
  webhook: {url: "https://hooks.example.com/tremor"}
  incidentIo: {url: "https://alerts.example.com/v2/http/source"}
  pagerduty: {trigger: true}
  komodor: {url: "https://events.example.com/komodor"}
"""
SINK_CREDENTIALS = (
    "TREMOR_SINK_SECRET",
    "TREMOR_INCIDENT_IO_TOKEN",
    "TREMOR_PAGERDUTY_ROUTING_KEY",
    "TREMOR_KOMODOR_API_KEY",
)


@pytest.fixture
def posts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every sink configured, with its credential, and the hosts that were sent to."""
    use_config(tmp_path, monkeypatch, approvals_yaml() + ALL_SINKS)
    for name in SINK_CREDENTIALS:
        monkeypatch.setenv(name, "s3cret")
    sent: list[str] = []

    def post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        sent.append(str(urlsplit(url).hostname))
        return 202

    monkeypatch.setattr("tremor.sink._default_post", post)
    return sent


def test_a_job_sends_to_every_sink_in_the_tool_config(
    cluster: FakeCluster, engine: dict[str, Any], tmp_path: Path, posts: list[str]
) -> None:
    code, summary = _run(tmp_path)
    assert code == 0
    assert posts == [
        "hooks.example.com",
        "alerts.example.com",
        "events.pagerduty.com",
        "events.example.com",
    ]
    report = json.loads(Path(summary["reportJson"]).read_text(encoding="utf-8"))
    assert report["sink"]["delivered"] is True
    assert [d["platform"] for d in report["platformSinks"]] == [
        "incident_io",
        "pagerduty",
        "komodor",
    ]


@pytest.mark.parametrize("missing", SINK_CREDENTIALS)
def test_a_sink_without_its_credential_is_refused_before_the_fault(
    cluster: FakeCluster,
    engine: dict[str, Any],
    tmp_path: Path,
    posts: list[str],
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
) -> None:
    monkeypatch.delenv(missing)
    _refused(tmp_path, engine, f"in the tool config needs {missing} to be set")
    assert posts == []
    assert cluster.leases.objects == {}


def test_the_outcome_is_on_record_before_anything_is_sent(
    cluster: FakeCluster,
    engine: dict[str, Any],
    tmp_path: Path,
    posts: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An unreachable sink takes a while to give up on, and the pod can die meanwhile.
    early: list[str] = []

    def post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
        early.append(json.loads((tmp_path / "termination-log").read_text("utf-8"))["verdict"])
        return 400

    monkeypatch.setattr("tremor.sink._default_post", post)
    code, summary = _run(tmp_path)
    assert early == ["held"] * 4
    assert code == 0
    assert summary["verdict"] == "held"


def test_the_stored_report_says_what_the_sinks_did(
    cluster: FakeCluster,
    engine: dict[str, Any],
    tmp_path: Path,
    volume: Path,
    posts: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_config(
        tmp_path,
        monkeypatch,
        approvals_yaml() + ALL_SINKS + "reports:\n  volume: {claim: tremor-reports}\n",
    )
    _run(tmp_path)
    (stored,) = volume.glob("demo-survives-pod-loss/*/report.json")
    report = json.loads(stored.read_text(encoding="utf-8"))
    assert report["sink"]["delivered"] is True
    assert len(report["platformSinks"]) == 3


# --- the verdict endpoint -------------------------------------------------------------


@pytest.fixture
def verdicts(cluster: FakeCluster, monkeypatch: pytest.MonkeyPatch) -> FakeVerdictStore:
    store = FakeVerdictStore(cluster)
    monkeypatch.setattr(run_resource, "build_verdict_store", lambda namespace: store)
    return store


def test_the_run_publishes_its_verdict_when_there_is_an_endpoint(
    cluster: FakeCluster,
    engine: dict[str, Any],
    verdicts: FakeVerdictStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_config(tmp_path, monkeypatch, approvals_yaml() + "verdictEndpoint: {}\n")
    code, summary = _run(tmp_path)
    assert code == 0
    live = verdicts.live["demo-survives-pod-loss"]
    assert (live.verdict, live.job, live.run_id) == ("held", JOB, summary["runId"])
    uid = cluster.experiments["demo-survives-pod-loss"]["metadata"]["uid"]
    assert verdicts.owners == {"demo-survives-pod-loss": uid}


def test_without_an_endpoint_nothing_is_published(
    cluster: FakeCluster, engine: dict[str, Any], verdicts: FakeVerdictStore, tmp_path: Path
) -> None:
    assert _run(tmp_path)[0] == 0
    assert verdicts.live == {}


def test_a_refused_run_publishes_nothing(
    cluster: FakeCluster,
    engine: dict[str, Any],
    verdicts: FakeVerdictStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_config(tmp_path, monkeypatch, approvals_yaml() + "verdictEndpoint: {}\n")
    cluster.halt = HaltFlag(reason="drill")
    assert _run(tmp_path)[0] == 2
    assert verdicts.live == {}


def test_a_verdict_that_cannot_be_published_does_not_stop_the_run(
    cluster: FakeCluster,
    engine: dict[str, Any],
    verdicts: FakeVerdictStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    use_config(tmp_path, monkeypatch, approvals_yaml() + "verdictEndpoint: {}\n")
    monkeypatch.setattr("tremor.verdict.CLOSE_SECONDS", 0.1)
    verdicts.fail = True
    code, summary = _run(tmp_path)
    assert (code, summary["verdict"]) == (0, "held")
    assert "verdict endpoint" in capsys.readouterr().err
