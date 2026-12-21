"""Organisation settings in the tool config: sinks, trackers and approvers.

A fork keeps every organisation setting in one file, so these sections sit beside
the allowlist. Credentials never go in the file: unknown keys are refused, so a
``token`` key is an error, and URLs carrying credentials are refused too.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tremor import toolconfig
from tremor.toolconfig import ToolConfig, ToolConfigError, load_tool_config


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


FULL = """\
allowedContexts: [prod-eu-west-1]
sinks:
  webhook:
    url: https://hooks.example.test/tremor
    format: cloudevents
  incidentIo:
    url: https://api.incident.io/v2/alert_events/http/01ABC
    page: true
  pagerduty:
    trigger: true
  komodor:
    url: https://api.komodor.com/mgmt/v1/events
trackers:
  github:
    repo: acme/reliability
approvals:
  approvers: [alice, bob]
"""


def test_organisation_sections_default_to_off() -> None:
    config = ToolConfig()
    assert config.sinks.webhook is None
    assert config.sinks.incident_io is None
    assert config.sinks.pagerduty is None
    assert config.sinks.komodor is None
    assert config.trackers.github is None
    assert config.trackers.jira is None
    assert config.approvals.approvers == []


def test_full_organisation_config_loads(tmp_path: Path) -> None:
    config = load_tool_config(_write(tmp_path / "config.yaml", FULL))

    assert config.sinks.webhook is not None
    assert config.sinks.webhook.format == "cloudevents"
    assert config.sinks.incident_io is not None
    assert config.sinks.incident_io.page is True
    assert config.sinks.pagerduty is not None
    assert config.sinks.pagerduty.trigger is True
    assert config.sinks.komodor is not None
    assert config.trackers.github is not None
    assert config.trackers.github.repo == "acme/reliability"
    assert config.approvals.approvers == ["alice", "bob"]


def test_paging_and_triggering_stay_off_unless_set(tmp_path: Path) -> None:
    body = (
        "sinks:\n"
        "  incidentIo: {url: 'https://api.incident.io/v2/alert_events/http/01ABC'}\n"
        "  pagerduty: {}\n"
    )
    config = load_tool_config(_write(tmp_path / "config.yaml", body))
    assert config.sinks.incident_io is not None
    assert config.sinks.incident_io.page is False
    assert config.sinks.pagerduty is not None
    assert config.sinks.pagerduty.trigger is False


def test_jira_tracker_loads(tmp_path: Path) -> None:
    body = (
        "trackers:\n"
        "  jira:\n"
        "    site: https://acme.atlassian.net\n"
        "    project: OPS\n"
        "    issueType: Bug\n"
        "    fieldsFile: config/jira-fields.json\n"
    )
    config = load_tool_config(_write(tmp_path / "config.yaml", body))
    jira = config.trackers.jira
    assert jira is not None
    assert jira.site == "https://acme.atlassian.net"
    assert (jira.project, jira.issue_type) == ("OPS", "Bug")
    assert jira.fields_file == "config/jira-fields.json"


@pytest.mark.parametrize(
    "body",
    [
        # Credentials are never accepted as keys.
        "sinks:\n  webhook: {url: 'https://h.example.test/x', secret: abc}\n",
        "sinks:\n  komodor: {url: 'https://h.example.test/x', apiKey: abc}\n",
        "trackers:\n  github: {repo: a/b, token: abc}\n",
        "trackers:\n  jira: {site: 'https://a.atlassian.net', project: OPS, apiToken: x}\n",
        # Nor inside a URL.
        "sinks:\n  webhook: {url: 'https://user:pw@h.example.test/x'}\n",
        "sinks:\n  komodor: {url: 'https://h.example.test/x?api_key=abc'}\n",
        "sinks:\n  webhook: {url: 'http://h.example.test/x'}\n",
        "trackers:\n  jira: {site: 'https://me:pw@a.atlassian.net', project: OPS}\n",
        # Shapes.
        "sinks:\n  webhook: {url: 'https://h.example.test/x', format: xml}\n",
        "trackers:\n  github: {repo: not-a-repo}\n",
        "trackers:\n  jira: {site: 'https://a.atlassian.net', project: 'ops lower'}\n",
        "approvals:\n  approvers: ['']\n",
        "approvals:\n  approvers: [alice, Alice]\n",
    ],
)
def test_bad_organisation_settings_are_refused(tmp_path: Path, body: str) -> None:
    with pytest.raises(ToolConfigError):
        load_tool_config(_write(tmp_path / "config.yaml", body))


def test_only_one_tracker_may_be_set(tmp_path: Path) -> None:
    body = (
        "trackers:\n"
        "  github: {repo: a/b}\n"
        "  jira: {site: 'https://a.atlassian.net', project: OPS}\n"
    )
    with pytest.raises(ToolConfigError, match="one tracker"):
        load_tool_config(_write(tmp_path / "config.yaml", body))


def test_approver_check_is_case_insensitive() -> None:
    config = ToolConfig.model_validate({"approvals": {"approvers": ["Alice"]}})
    assert config.approvals.allows("alice")
    assert config.approvals.allows(" ALICE ")
    assert not config.approvals.allows("mallory")


def test_empty_approver_list_allows_anyone() -> None:
    assert ToolConfig().approvals.allows("anyone")


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_group_writable_file_on_a_read_only_mount_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ConfigMap volume is mounted read-only, so its file mode cannot widen anything."""
    path = _write(tmp_path / "config.yaml", "allowedContexts: [kind-tremor]\n")
    path.chmod(0o664)
    monkeypatch.setattr(toolconfig, "_on_read_only_mount", lambda _p: True)

    assert load_tool_config(path).allowed_contexts == ["kind-tremor"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_group_writable_file_on_a_writable_mount_is_still_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(tmp_path / "config.yaml", "allowedContexts: [kind-tremor]\n")
    path.chmod(0o664)
    monkeypatch.setattr(toolconfig, "_on_read_only_mount", lambda _p: False)

    with pytest.raises(ToolConfigError, match="writable"):
        load_tool_config(path)
