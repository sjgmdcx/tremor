"""Commands read organisation settings from the tool config when no flag is given.

Flags still win, so a person can override the fork's defaults for one command.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tremor import cli, sink
from tremor.platforms import KOMODOR_API_KEY_ENV
from tremor.sink import SINK_SECRET_ENV
from tremor.toolconfig import CONFIG_ENV

from .fakes import FakeClock, FakeEngine, FakeProber
from .test_readback import _write_findings
from .test_sink import Replies

HOOK = "https://hooks.example.test/tremor"
OTHER_HOOK = "https://other.example.test/tremor"
KOMODOR = "https://komodor.example.test/events"


@pytest.fixture(autouse=True)
def _fake_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)


@pytest.fixture(autouse=True)
def _no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (SINK_SECRET_ENV, KOMODOR_API_KEY_ENV, "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    path = tmp_path / "tremor.yaml"
    path.write_text(body, encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv(CONFIG_ENV, str(path))
    return path


def _fake_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "build_engine", lambda context, name="kubernetes": FakeEngine())
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())


def _no_engine(*_: object) -> object:
    raise AssertionError("engine must not be built")


def _report(out: Path) -> dict[str, object]:
    (report,) = out.rglob("report.json")
    data: dict[str, object] = json.loads(report.read_text(encoding="utf-8"))
    return data


# Sinks


def test_run_sends_to_the_configured_webhook(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, f"sinks:\n  webhook: {{url: '{HOOK}', format: cloudevents}}\n")
    monkeypatch.setenv(SINK_SECRET_ENV, "s")
    _fake_cluster(monkeypatch)
    replies = Replies(200)
    monkeypatch.setattr(sink, "_default_post", replies)
    out = tmp_path / "reports"

    code = cli.main(["run", str(experiment_file), "--report-dir", str(out), "--yes"])

    assert code == 0
    assert [c["url"] for c in replies.calls] == [HOOK]
    delivered = _report(out)["sink"]
    assert isinstance(delivered, dict)
    assert delivered["format"] == "cloudevents"


def test_sink_flag_overrides_the_configured_url(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, f"sinks:\n  webhook: {{url: '{HOOK}'}}\n")
    monkeypatch.setenv(SINK_SECRET_ENV, "s")
    _fake_cluster(monkeypatch)
    replies = Replies(200)
    monkeypatch.setattr(sink, "_default_post", replies)

    code = cli.main(
        [
            "run",
            str(experiment_file),
            "--report-dir",
            str(tmp_path / "r"),
            "--yes",
            "--sink",
            OTHER_HOOK,
        ]
    )

    assert code == 0
    assert [c["url"] for c in replies.calls] == [OTHER_HOOK]


def test_configured_sink_without_its_secret_refuses_before_the_cluster(
    experiment_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _config(tmp_path, monkeypatch, f"sinks:\n  komodor: {{url: '{KOMODOR}'}}\n")
    monkeypatch.setattr(cli, "build_engine", _no_engine)

    code = cli.main(["run", str(experiment_file), "--yes"])

    assert code == 2
    err = capsys.readouterr().err
    assert KOMODOR_API_KEY_ENV in err
    assert "tool config" in err


def test_no_config_sinks_skips_them(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(
        tmp_path,
        monkeypatch,
        f"sinks:\n  webhook: {{url: '{HOOK}'}}\n  komodor: {{url: '{KOMODOR}'}}\n",
    )
    _fake_cluster(monkeypatch)
    replies = Replies(200)
    monkeypatch.setattr(sink, "_default_post", replies)
    out = tmp_path / "reports"

    code = cli.main(
        ["run", str(experiment_file), "--report-dir", str(out), "--yes", "--no-config-sinks"]
    )

    assert code == 0
    assert replies.calls == []
    assert _report(out).get("sink") is None


def test_configured_komodor_sink_is_used(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, f"sinks:\n  komodor: {{url: '{KOMODOR}'}}\n")
    monkeypatch.setenv(KOMODOR_API_KEY_ENV, "k")
    _fake_cluster(monkeypatch)
    replies = Replies(200)
    monkeypatch.setattr(sink, "_default_post", replies)

    code = cli.main(["run", str(experiment_file), "--report-dir", str(tmp_path / "r"), "--yes"])

    assert code == 0
    assert [c["url"] for c in replies.calls] == [KOMODOR]


def test_broken_tool_config_stops_a_run(
    experiment_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _config(tmp_path, monkeypatch, "sinks:\n  webhok: {}\n")
    monkeypatch.setattr(cli, "build_engine", _no_engine)

    assert cli.main(["run", str(experiment_file), "--yes"]) == 2
    assert "tremor config check" in capsys.readouterr().err


# Trackers


def test_track_uses_the_configured_github_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _config(tmp_path, monkeypatch, "trackers:\n  github: {repo: acme/reliability}\n")
    findings_dir = _write_findings(tmp_path)

    code = cli.main(["track", "--findings-dir", str(findings_dir), "--dry-run"])

    assert code == 0
    assert "would create" in capsys.readouterr().out


def test_track_uses_the_configured_jira_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _config(
        tmp_path,
        monkeypatch,
        "trackers:\n  jira: {site: 'https://acme.atlassian.net', project: OPS}\n",
    )
    findings_dir = _write_findings(tmp_path)

    code = cli.main(["track", "--findings-dir", str(findings_dir), "--dry-run"])

    assert code == 0
    assert "would create" in capsys.readouterr().out


def test_track_without_flag_or_config_says_what_to_set(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    findings_dir = _write_findings(tmp_path)

    code = cli.main(["track", "--findings-dir", str(findings_dir), "--dry-run"])

    assert code == 2
    err = capsys.readouterr().err
    assert "--repo" in err
    assert "trackers" in err


@pytest.mark.parametrize("command", ["status", "verify"])
def test_read_back_uses_the_configured_github_repo(
    command: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _config(tmp_path, monkeypatch, "trackers:\n  github: {repo: acme/reliability}\n")
    findings_dir = _write_findings(tmp_path)
    args = [command, "--findings-dir", str(findings_dir)]
    if command == "verify":
        args.insert(1, str(tmp_path / "missing-run"))
        # A missing run record fails first; that proves --repo was not demanded.
        assert cli.main(args) == 2
        assert "cannot read run record" in capsys.readouterr().err
        return

    # Reaching the token check proves the repository came from the config.
    assert cli.main(args) == 2
    assert "GITHUB_TOKEN" in capsys.readouterr().err


def test_status_without_repo_or_config_says_what_to_set(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    findings_dir = _write_findings(tmp_path)

    assert cli.main(["status", "--findings-dir", str(findings_dir)]) == 2
    err = capsys.readouterr().err
    assert "--repo" in err
    assert "trackers.github" in err


# Approvers


def test_approve_refuses_a_name_not_on_the_approver_list(
    experiment_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _config(tmp_path, monkeypatch, "approvals:\n  approvers: [alice]\n")
    approvals = tmp_path / "approvals"

    code = cli.main(
        ["approve", str(experiment_file), "--by", "mallory", "--approvals-dir", str(approvals)]
    )

    assert code == 2
    assert "approvers" in capsys.readouterr().err
    assert not approvals.exists() or not any(approvals.iterdir())


def test_approve_accepts_a_listed_name_in_any_case(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, "approvals:\n  approvers: [Alice]\n")

    code = cli.main(
        [
            "approve",
            str(experiment_file),
            "--by",
            "alice",
            "--approvals-dir",
            str(tmp_path / "approvals"),
        ]
    )

    assert code == 0


def test_run_approved_refuses_an_approval_by_someone_no_longer_listed(
    experiment_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    approvals = str(tmp_path / "approvals")
    assert (
        cli.main(["approve", str(experiment_file), "--by", "bob", "--approvals-dir", approvals])
        == 0
    )
    _config(tmp_path, monkeypatch, "approvals:\n  approvers: [alice]\n")
    monkeypatch.setattr(cli, "build_engine", _no_engine)

    code = cli.main(
        ["run", str(experiment_file), "--yes", "--approved", "--approvals-dir", approvals]
    )

    assert code == 2
    assert "bob" in capsys.readouterr().err
