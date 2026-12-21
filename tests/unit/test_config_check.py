"""``tremor config check``: validate a fork's tool config offline and say what is wrong."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tremor import cli
from tremor.apigroup import API_GROUP_ENV, DEFAULT_API_GROUP
from tremor.configcheck import check_config
from tremor.jira import JIRA_EMAIL_ENV, JIRA_TOKEN_ENV
from tremor.platforms import INCIDENT_IO_TOKEN_ENV
from tremor.sink import SINK_SECRET_ENV
from tremor.toolconfig import CONFIG_ENV

GOOD = """\
allowedContexts: [prod-eu-west-1]
protectedNamespaces: [monitoring]
sinks:
  webhook: {url: 'https://hooks.example.test/tremor'}
trackers:
  github: {repo: acme/reliability}
approvals:
  approvers: [alice]
"""


def _write(path: Path, text: str, mode: int = 0o600) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


@pytest.fixture(autouse=True)
def _no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (SINK_SECRET_ENV, "GITHUB_TOKEN", INCIDENT_IO_TOKEN_ENV):
        monkeypatch.delenv(name, raising=False)


def test_good_config_is_valid_and_lists_the_credentials_it_needs(tmp_path: Path) -> None:
    report = check_config(_write(tmp_path / "tremor.yaml", GOOD), environ={})

    assert report.errors == []
    assert report.valid
    needed = {(e.name, e.section) for e in report.env}
    assert (SINK_SECRET_ENV, "sinks.webhook") in needed
    assert ("GITHUB_TOKEN", "trackers.github") in needed
    assert not any(e.present for e in report.env)
    # Missing credentials are warnings offline: a laptop check has no Secrets.
    assert any(SINK_SECRET_ENV in w.message for w in report.warnings)


def test_strict_counts_warnings_as_failures(tmp_path: Path) -> None:
    report = check_config(_write(tmp_path / "tremor.yaml", GOOD), environ={})
    assert report.valid
    assert not report.passes(strict=True)

    env = {SINK_SECRET_ENV: "s", "GITHUB_TOKEN": "t"}
    report = check_config(_write(tmp_path / "tremor.yaml", GOOD), environ=env)
    assert report.passes(strict=True)


def test_credential_key_names_its_environment_variable(tmp_path: Path) -> None:
    body = "sinks:\n  incidentIo: {url: 'https://api.incident.io/v2/x', token: abc}\n"
    report = check_config(_write(tmp_path / "tremor.yaml", body), environ={})

    assert not report.valid
    (error,) = report.errors
    assert error.key == "sinks.incidentIo.token"
    assert "never" in error.message
    assert INCIDENT_IO_TOKEN_ENV in error.message
    assert "abc" not in error.message


def test_jira_credentials_point_to_both_variables(tmp_path: Path) -> None:
    body = "trackers:\n  jira: {site: 'https://a.atlassian.net', project: OPS, email: me@a.test}\n"
    (error,) = check_config(_write(tmp_path / "tremor.yaml", body), environ={}).errors
    assert JIRA_EMAIL_ENV in error.message
    assert JIRA_TOKEN_ENV in error.message


def test_misspelt_key_is_an_error_with_its_path(tmp_path: Path) -> None:
    body = "allowedContext: [kind-tremor]\nnodeFaults: {maxNode: 2}\n"
    report = check_config(_write(tmp_path / "tremor.yaml", body), environ={})

    keys = sorted(e.key for e in report.errors)
    assert keys == ["allowedContext", "nodeFaults.maxNode"]
    assert all("unknown key" in e.message for e in report.errors)


def test_every_problem_is_reported_not_just_the_first(tmp_path: Path) -> None:
    body = (
        "nodeFaults: {maxNodes: 99}\n"
        "sinks:\n  webhook: {url: 'http://plain.example.test'}\n"
        "trackers:\n  github: {repo: nope}\n"
    )
    report = check_config(_write(tmp_path / "tremor.yaml", body), environ={})
    assert {e.key for e in report.errors} == {
        "nodeFaults.maxNodes",
        "sinks.webhook.url",
        "trackers.github.repo",
    }


def test_missing_file_named_explicitly_is_an_error(tmp_path: Path) -> None:
    report = check_config(tmp_path / "absent.yaml", environ={})
    assert not report.valid
    assert "not found" in report.errors[0].message


def test_missing_default_file_is_a_warning(tmp_path: Path) -> None:
    report = check_config(None, environ={"XDG_CONFIG_HOME": str(tmp_path)})

    assert report.source == "default"
    assert report.valid
    assert any("nothing is allowed" in w.message for w in report.warnings)


def test_env_var_path_is_reported_as_the_source(tmp_path: Path) -> None:
    path = _write(tmp_path / "tremor.yaml", GOOD)
    report = check_config(None, environ={CONFIG_ENV: str(path)})
    assert report.source == f"${CONFIG_ENV}"
    assert report.path == path


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_group_writable_file_is_an_error(tmp_path: Path) -> None:
    report = check_config(_write(tmp_path / "tremor.yaml", GOOD, 0o666), environ={})
    assert not report.valid
    assert "writable" in report.errors[0].message


@pytest.mark.parametrize("body", ["- a\n", "a: [\n"])
def test_unreadable_yaml_is_an_error(tmp_path: Path, body: str) -> None:
    assert not check_config(_write(tmp_path / "tremor.yaml", body), environ={}).valid


def test_empty_allowlist_is_a_warning(tmp_path: Path) -> None:
    report = check_config(_write(tmp_path / "tremor.yaml", "protectedNamespaces: [x]\n"), {})
    assert report.valid
    assert any(w.key == "allowedContexts" for w in report.warnings)


def test_chaosd_files_missing_here_are_warnings(tmp_path: Path) -> None:
    body = "allowedContexts: [a]\nchaosd: {caFile: /nonexistent/ca.pem}\n"
    report = check_config(_write(tmp_path / "tremor.yaml", body), environ={})
    assert report.valid
    assert any(w.key == "chaosd.caFile" for w in report.warnings)


def test_chaosd_key_without_cert_is_an_error(tmp_path: Path) -> None:
    ca = _write(tmp_path / "ca.pem", "x")
    body = f"allowedContexts: [a]\nchaosd: {{caFile: {ca}, keyFile: {ca}}}\n"
    report = check_config(_write(tmp_path / "tremor.yaml", body), environ={})
    assert any(e.key == "chaosd.certFile" for e in report.errors)


def test_jira_fields_file_must_be_a_json_object(tmp_path: Path) -> None:
    fields = _write(tmp_path / "fields.json", "[1, 2]")
    body = (
        "allowedContexts: [a]\n"
        f"trackers:\n  jira: {{site: 'https://a.atlassian.net', project: OPS, "
        f"fieldsFile: {fields}}}\n"
    )
    report = check_config(_write(tmp_path / "tremor.yaml", body), environ={})
    assert any(e.key == "trackers.jira.fieldsFile" for e in report.errors)


def test_cli_prints_problems_and_exits_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(tmp_path / "tremor.yaml", "sinks:\n  webhook: {url: 'http://x.test'}\n")

    code = cli.main(["config", "check", str(path)])

    assert code == 1
    out = capsys.readouterr().out
    assert "sinks.webhook.url" in out
    assert "invalid" in out


def test_cli_passes_a_good_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(["config", "check", str(_write(tmp_path / "tremor.yaml", GOOD))])

    assert code == 0
    out = capsys.readouterr().out
    assert "valid" in out
    assert SINK_SECRET_ENV in out


def test_cli_strict_fails_on_missing_credentials(tmp_path: Path) -> None:
    path = _write(tmp_path / "tremor.yaml", GOOD)
    assert cli.main(["config", "check", str(path), "--strict"]) == 1


def test_cli_json_never_prints_credential_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(SINK_SECRET_ENV, "very-secret-value")
    path = _write(tmp_path / "tremor.yaml", GOOD)

    code = cli.main(["config", "check", str(path), "--json"])

    assert code == 0
    raw = capsys.readouterr().out
    assert "very-secret-value" not in raw
    doc = json.loads(raw)
    assert doc["valid"] is True
    assert doc["path"] == str(path)
    webhook = next(e for e in doc["env"] if e["name"] == SINK_SECRET_ENV)
    assert webhook == {"name": SINK_SECRET_ENV, "section": "sinks.webhook", "present": True}


def test_shipped_example_config_is_valid() -> None:
    example = Path(__file__).resolve().parents[2] / "config" / "tremor.example.yaml"
    report = check_config(example, environ={})
    assert report.errors == []
    assert report.config is not None


def test_effective_api_group_defaults(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    report = check_config(_write(tmp_path / "tremor.yaml", GOOD), environ={})
    assert report.api_group is not None
    assert (report.api_group.group, report.api_group.source) == (DEFAULT_API_GROUP, "default")

    assert cli.main(["config", "check", str(tmp_path / "tremor.yaml")]) == 0
    assert f"API group: {DEFAULT_API_GROUP} (default)" in capsys.readouterr().out


def test_api_group_from_the_config_file(tmp_path: Path) -> None:
    path = _write(tmp_path / "tremor.yaml", GOOD + "apiGroup: chaos.acme.example\n")
    report = check_config(path, environ={})
    assert report.api_group is not None
    assert (report.api_group.group, report.api_group.source) == ("chaos.acme.example", "config")
    assert report.to_json()["apiGroup"] == {"group": "chaos.acme.example", "source": "config"}


def test_env_overriding_a_different_config_group_is_a_warning(tmp_path: Path) -> None:
    path = _write(tmp_path / "tremor.yaml", GOOD + "apiGroup: chaos.acme.example\n")
    report = check_config(path, environ={API_GROUP_ENV: "tremor.acme.example"})
    assert report.api_group is not None
    assert report.api_group.group == "tremor.acme.example"
    assert any(w.key == "apiGroup" and API_GROUP_ENV in w.message for w in report.warnings)


def test_bad_api_group_in_env_is_an_error(tmp_path: Path) -> None:
    report = check_config(_write(tmp_path / "tremor.yaml", GOOD), environ={API_GROUP_ENV: "x"})
    assert any(e.key == f"${API_GROUP_ENV}" for e in report.errors)


def test_bad_api_group_in_config_is_an_error_with_its_key(tmp_path: Path) -> None:
    report = check_config(_write(tmp_path / "tremor.yaml", "apiGroup: Tremor\n"), environ={})
    assert any(e.key == "apiGroup" and "lower-case" in e.message for e in report.errors)


def test_owner_is_shown_and_checked(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _write(tmp_path / "tremor.yaml", GOOD + "owner: acme\n")
    assert cli.main(["config", "check", str(path)]) == 0
    out = capsys.readouterr().out
    assert "owner: acme (from owner)" in out
    assert "API group: tremor.acme.github.io (from owner)" in out
    report = check_config(path, environ={"TREMOR_OWNER": "ac_me"})
    assert any(e.key == "$TREMOR_OWNER" for e in report.errors)
