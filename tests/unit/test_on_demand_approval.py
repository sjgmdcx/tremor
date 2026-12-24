"""Approvals that let other platforms ask for runs: a signed number of them, until a signed date."""

from __future__ import annotations

import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.crds import approval_crd
from tremor.resources import ExperimentApproval, ResourceError, approval_manifest, to_manifest
from tremor.signed_approval import ApprovalRefusedError, Proof, authenticate, message
from tremor.toolconfig import ApprovalSettings

from .freezes import use_config
from .signers import APPROVALS, sign, signed_approval

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
LIMITS = {"maxRuns": 5, "until": "2027-01-31T17:00:00Z"}


@pytest.fixture
def manifest(valid_yaml: str) -> dict[str, Any]:
    return to_manifest(yaml.safe_load(valid_yaml))


@pytest.fixture
def approval(manifest: dict[str, Any]) -> dict[str, Any]:
    return signed_approval(manifest, "on-demand", at=NOW, on_demand=LIMITS)


def _check(doc: dict[str, Any], *, now: datetime = NOW, standing: bool = False) -> list[Proof]:
    return authenticate(
        ExperimentApproval.from_resource(doc),
        ApprovalSettings.model_validate(APPROVALS),
        now=now,
        standing=standing,
    )


@pytest.mark.parametrize(
    "limits",
    [
        {**LIMITS, "maxRuns": 6},
        {**LIMITS, "until": "2027-02-28T17:00:00Z"},
        None,
    ],
)
def test_the_limits_are_signed(approval: dict[str, Any], limits: dict[str, Any] | None) -> None:
    _check(approval)
    approval["spec"]["onDemand"] = limits
    with pytest.raises(ApprovalRefusedError, match="none of alice's keys"):
        _check(approval)


def test_an_approval_of_one_run_cannot_be_turned_into_one_of_many(
    manifest: dict[str, Any],
) -> None:
    single = signed_approval(manifest, "once", at=NOW)
    single["spec"]["onDemand"] = LIMITS
    with pytest.raises(ApprovalRefusedError, match="none of alice's keys"):
        _check(single)


def test_the_signed_text_names_both_limits(approval: dict[str, Any]) -> None:
    parsed = ExperimentApproval.from_resource(approval)
    text = message(parsed, approver="alice", method="ssh", signed_at=NOW).decode()
    assert '"onDemand":{"maxRuns":5,"until":"2027-01-31T17:00:00Z"}' in text


def test_it_lasts_until_its_date_and_not_valid_hours(approval: dict[str, Any]) -> None:
    _check(approval, now=datetime(2027, 1, 31, 16, 59, tzinfo=timezone.utc))
    with pytest.raises(ApprovalRefusedError, match="ended on 2027-01-31T17:00:00Z"):
        _check(approval, now=datetime(2027, 1, 31, 17, 0, tzinfo=timezone.utc))


def test_a_scheduled_experiment_cannot_also_run_on_demand(approval: dict[str, Any]) -> None:
    with pytest.raises(ApprovalRefusedError, match="schedule"):
        _check(approval, standing=True)


@pytest.mark.parametrize(
    "limits",
    [
        {"maxRuns": 5},
        {"until": "2027-01-31T17:00:00Z"},
        {**LIMITS, "maxRuns": 0},
        {**LIMITS, "maxRuns": 1001},
        {**LIMITS, "until": "2027-01-31T17:00:00"},
        {**LIMITS, "forever": True},
    ],
)
def test_both_limits_are_required_and_bounded(
    manifest: dict[str, Any], limits: dict[str, Any]
) -> None:
    with pytest.raises(ResourceError, match="onDemand"):
        approval_manifest(manifest, approval_name="x", approved_by="alice", on_demand=limits)


def test_the_api_server_keeps_the_limits_as_they_were() -> None:
    (version,) = approval_crd()["spec"]["versions"]
    spec = version["schema"]["openAPIV3Schema"]["properties"]["spec"]
    assert set(spec["properties"]["onDemand"]["required"]) == {"maxRuns", "until"}
    assert "has(self.onDemand) == has(oldSelf.onDemand)" in str(spec["x-kubernetes-validations"])


# --- tremor approve -------------------------------------------------------------------------


@pytest.fixture
def file(manifest: dict[str, Any], tmp_path: Path) -> Path:
    path = tmp_path / "demo.yaml"
    path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return path


def _approve(file: Path, *extra: str) -> int:
    return cli.main(["approve", str(file), "--by", "alice", "--as-resource", *extra])


def _in(days: int) -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=days)


def test_approve_writes_the_limits_and_says_what_they_allow(
    file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    day = _in(30).date().isoformat()
    assert _approve(file, "--on-demand-runs", "5", "--until", day) == 0
    out = capsys.readouterr()
    assert yaml.safe_load(out.out)["spec"]["onDemand"] == {
        "maxRuns": 5,
        "until": f"{day}T23:59:59Z",
    }
    assert "up to 5 runs" in out.err
    assert "starts nothing itself" in out.err


def test_until_takes_a_time_with_its_offset(file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    day = _in(30).date().isoformat()
    assert _approve(file, "--on-demand-runs", "1", "--until", f"{day}T18:00:00+01:00") == 0
    doc = yaml.safe_load(capsys.readouterr().out)
    assert doc["spec"]["onDemand"]["until"] == f"{day}T17:00:00Z"


@pytest.mark.parametrize(
    ("extra", "why"),
    [
        (("--on-demand-runs", "5"), "--until"),
        (("--until", "2999-01-01"), "--on-demand-runs"),
        (("--on-demand-runs", "5", "--until", "soon"), "soon"),
        (("--on-demand-runs", "5", "--until", "2999-01-01T10:00:00"), "offset"),
        (("--on-demand-runs", "5", "--until", "2020-01-01"), "past"),
        (("--on-demand-runs", "0", "--until", "2999-01-01"), "maxRuns"),
    ],
)
def test_limits_that_cannot_work_are_refused(
    file: Path, capsys: pytest.CaptureFixture[str], extra: tuple[str, ...], why: str
) -> None:
    assert _approve(file, *extra) == 2
    out = capsys.readouterr()
    assert why in out.err
    assert out.out == ""


def test_a_scheduled_experiment_is_not_approved_on_demand(
    file: Path, manifest: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    manifest["spec"]["schedule"] = {"cron": "0 10 * * tue"}
    file.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    assert _approve(file, "--on-demand-runs", "5", "--until", "2999-01-01") == 2
    assert "schedule" in capsys.readouterr().err


def test_limits_are_for_resources_only(file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(["approve", str(file), "--by", "alice", "--on-demand-runs", "5"])
    assert code == 2
    assert "--as-resource" in capsys.readouterr().err


def test_a_countersigner_cannot_change_the_limits(
    file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = _approve(
        file, "--countersign", "x.yaml", "--sign-with", "key", "--on-demand-runs", "9"
    )
    assert code == 2
    assert "--countersign" in capsys.readouterr().err


def test_a_countersigner_hears_what_they_commit_to(
    file: Path,
    manifest: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = tmp_path / "id_bob"
    subprocess.run(  # noqa: S603
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],  # noqa: S607
        check=True,
    )
    use_config(tmp_path, monkeypatch, yaml.safe_dump({"approvals": APPROVALS}))
    until = _in(30).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc = approval_manifest(
        manifest,
        approval_name="x",
        approved_by="alice",
        on_demand={"maxRuns": 7, "until": until},
    )
    target = tmp_path / "approval.yaml"
    target.write_text(yaml.safe_dump(sign(doc, "alice")), encoding="utf-8")
    cli.main(
        ["approve", str(file), "--by", "bob", "--as-resource"]
        + ["--countersign", str(target), "--sign-with", str(key)]
    )
    assert "up to 7 runs" in capsys.readouterr().err
