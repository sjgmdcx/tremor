from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.unit.test_remediation_github import DEPLOYMENT, PATH, FakeRepo
from tremor import cli, remediation_cli
from tremor.findings import Finding, FindingKind, findings_document
from tremor.patches import make_patch
from tremor.remediation_github import GitHubRepo


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Tremor workspace with findings, plus a fixture checkout of the workload repo."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TREMOR_REMEDIATION", "1")
    monkeypatch.delenv("TREMOR_REMEDIATION_TOKEN", raising=False)
    finding = Finding(
        id="f-0123456789ab",
        kind=FindingKind.SINGLE_REPLICA,
        experiment="checkout-survives-pod-loss",
        context=None,
        occurrences=3,
        first_seen="2026-12-19T09:00:00Z",
        last_seen="2026-12-19T12:00:00Z",
        latest_report=None,
    )
    (tmp_path / "tremor-findings").mkdir()
    (tmp_path / "tremor-findings" / "findings.json").write_text(
        json.dumps(findings_document([finding])), encoding="utf-8"
    )
    checkout = tmp_path / "workload" / "deploy"
    checkout.mkdir(parents=True)
    (checkout / "checkout.yaml").write_text(DEPLOYMENT, encoding="utf-8")
    return tmp_path


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeRepo:
    repo = FakeRepo({PATH: DEPLOYMENT})

    def build(name: str, token: str) -> GitHubRepo:
        return GitHubRepo(name, token, transport=repo)

    monkeypatch.setattr(remediation_cli, "build_client", build)
    return repo


def _json(capsys: pytest.CaptureFixture[str]) -> Any:
    return json.loads(capsys.readouterr().out)


def _propose(capsys: pytest.CaptureFixture[str], *extra: str) -> str:
    code = cli.main(
        [
            "remediate",
            "propose",
            "--finding",
            "f-0123456789ab",
            "--repo",
            "acme/checkout",
            "--file",
            PATH,
            "--source-dir",
            "workload",
            "--by",
            "dana",
            "--json",
            *extra,
        ]
    )
    assert code == 0
    data = _json(capsys)
    assert data["status"] == "proposed"
    return str(data["id"])


def test_remediation_is_off_unless_enabled(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TREMOR_REMEDIATION")

    code = cli.main(
        [
            "remediate",
            "propose",
            "--finding",
            "f-0123456789ab",
            "--repo",
            "acme/checkout",
            "--file",
            PATH,
            "--by",
            "dana",
        ]
    )

    assert code == 2
    assert "TREMOR_REMEDIATION=1" in capsys.readouterr().err
    assert not (workspace / "tremor-proposals").exists()


def test_full_flow_with_both_gates(
    workspace: Path,
    fake: FakeRepo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid = _propose(capsys)
    assert (workspace / "tremor-proposals" / f"{pid}.json").is_file()

    assert cli.main(["remediate", "approve", pid, "--by", "dana"]) == 2
    assert "differs from" in capsys.readouterr().err

    assert cli.main(["remediate", "approve", pid, "--by", "sam", "--json"]) == 0
    assert _json(capsys)["status"] == "approved"

    assert cli.main(["remediate", "open-pr", pid]) == 2
    assert "TREMOR_REMEDIATION_TOKEN" in capsys.readouterr().err
    assert fake.requests == []

    monkeypatch.setenv("TREMOR_REMEDIATION_TOKEN", "test-token")
    assert cli.main(["remediate", "open-pr", pid, "--json"]) == 0
    opened = _json(capsys)
    assert opened["status"] == "pr_open"
    assert opened["pullRequest"]["number"] == 1
    assert fake.pulls[1]["draft"] is True

    assert cli.main(["remediate", "status", pid, "--json"]) == 0
    status = _json(capsys)
    assert status["pullRequestState"]["matchesApproval"] is True
    assert status["pullRequestState"]["merged"] is False


def test_open_pr_dry_run_sends_nothing(
    workspace: Path, fake: FakeRepo, capsys: pytest.CaptureFixture[str]
) -> None:
    pid = _propose(capsys)
    cli.main(["remediate", "approve", pid, "--by", "sam"])
    capsys.readouterr()

    assert cli.main(["remediate", "open-pr", pid, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "tremor/remediate-" in out
    assert "draft" in out
    assert fake.requests == []


def test_edit_clears_approval(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pid = _propose(capsys)
    cli.main(["remediate", "approve", pid, "--by", "sam"])
    capsys.readouterr()
    patch = workspace / "new.diff"
    after = DEPLOYMENT.replace("replicas: 1", "replicas: 3")
    patch.write_text(make_patch({PATH: (DEPLOYMENT, after)}), encoding="utf-8")

    code = cli.main(
        [
            "remediate",
            "edit",
            pid,
            "--patch-file",
            str(patch),
            "--by",
            "lee",
            "--source-dir",
            "workload",
            "--json",
        ]
    )

    assert code == 0
    data = _json(capsys)
    assert data["status"] == "proposed"
    assert data["approval"] is None
    assert data["authors"] == ["dana", "lee"]


def test_blocked_open_is_recorded_on_the_proposal(
    workspace: Path,
    fake: FakeRepo,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pid = _propose(capsys)
    cli.main(["remediate", "approve", pid, "--by", "sam"])
    fake.push("main", {PATH: DEPLOYMENT.replace("app: checkout", "app: other")})
    monkeypatch.setenv("TREMOR_REMEDIATION_TOKEN", "test-token")
    capsys.readouterr()

    assert cli.main(["remediate", "open-pr", pid]) == 1
    assert "changed on main" in capsys.readouterr().err
    record = json.loads((workspace / "tremor-proposals" / f"{pid}.json").read_text())
    assert "changed on main" in record["lastError"]
    assert record["pullRequest"] is None


def test_reject_list_and_show(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pid = _propose(capsys)

    assert cli.main(["remediate", "reject", pid, "--by", "sam", "--reason", "not ours"]) == 0
    capsys.readouterr()
    assert cli.main(["remediate", "approve", pid, "--by", "sam"]) == 2
    capsys.readouterr()

    assert cli.main(["remediate", "list", "--json"]) == 0
    listed = _json(capsys)
    assert [(p["id"], p["status"]) for p in listed["proposals"]] == [(pid, "rejected")]

    assert cli.main(["remediate", "show", pid]) == 0
    shown = capsys.readouterr().out
    assert "rejected" in shown
    assert "not ours" in shown
    assert "+  replicas: 2" in shown


def test_propose_needs_a_template_for_kinds_without_a_default(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = json.loads((workspace / "tremor-findings" / "findings.json").read_text())
    data["findings"][0]["kind"] = "refuted"
    (workspace / "tremor-findings" / "findings.json").write_text(json.dumps(data))

    code = cli.main(
        [
            "remediate",
            "propose",
            "--finding",
            "f-0123456789ab",
            "--repo",
            "acme/checkout",
            "--file",
            PATH,
            "--source-dir",
            "workload",
            "--by",
            "dana",
        ]
    )

    assert code == 2
    assert "--template or --fix-command" in capsys.readouterr().err


def test_propose_unknown_finding(workspace: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(
        [
            "remediate",
            "propose",
            "--finding",
            "f-ffffffffffff",
            "--repo",
            "acme/checkout",
            "--file",
            PATH,
            "--source-dir",
            "workload",
            "--by",
            "dana",
        ]
    )

    assert code == 2
    assert "no finding" in capsys.readouterr().err


def test_propose_with_fix_command(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    after = DEPLOYMENT.replace("replicas: 1", "replicas: 2")
    fix = {
        "title": "Two replicas",
        "problem": "One pod.",
        "patch": make_patch({PATH: (DEPLOYMENT, after)}),
    }

    def run(argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes]:
        return 0, json.dumps(fix).encode()

    monkeypatch.setattr(remediation_cli, "fix_runner", run)

    pid = _propose(capsys, "--fix-command", "my-agent")
    record = json.loads((workspace / "tremor-proposals" / f"{pid}.json").read_text())
    assert record["source"] == "agent"


SCHEMA_FILE = Path(__file__).resolve().parents[2] / "schemas" / "proposal.schema.json"


def test_schema_command_works_while_disabled(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("TREMOR_REMEDIATION", raising=False)

    assert cli.main(["remediate", "schema"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["title"] == "Proposal"
    assert "contentHash" in printed["properties"]
    assert "status" in printed["properties"]


def test_committed_proposal_schema_is_current(capsys: pytest.CaptureFixture[str]) -> None:
    assert SCHEMA_FILE.exists(), "run: tremor remediate schema > schemas/proposal.schema.json"
    cli.main(["remediate", "schema"])
    printed = json.loads(capsys.readouterr().out)
    assert json.loads(SCHEMA_FILE.read_text(encoding="utf-8")) == printed
