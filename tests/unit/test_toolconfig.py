"""Tremor's own tool config: the shared kube context allowlist and node fault limits."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tremor.toolconfig import (
    CONFIG_ENV,
    MAX_NODES_CEILING,
    ContextNotAllowedError,
    ToolConfig,
    ToolConfigError,
    check_context_allowed,
    default_config_path,
    effective_allowlist,
    load_tool_config,
)


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def test_missing_file_gives_an_empty_allowlist(tmp_path: Path) -> None:
    config = load_tool_config(tmp_path / "absent.yaml")
    assert config.allowed_contexts == []
    assert config.node_faults.max_nodes == 1
    assert config.chaosd is None


def test_empty_allowlist_refuses_every_context() -> None:
    with pytest.raises(ContextNotAllowedError, match="not on the allowlist"):
        check_context_allowed("kind-tremor", ToolConfig())


def test_listed_context_is_allowed(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.yaml", "allowedContexts: [kind-tremor]\n")
    config = load_tool_config(path)
    check_context_allowed("kind-tremor", config)
    with pytest.raises(ContextNotAllowedError):
        check_context_allowed("prod-eu-west-1", config)


def test_unknown_current_context_is_refused() -> None:
    config = ToolConfig(allowed_contexts=["kind-tremor"])
    with pytest.raises(ContextNotAllowedError, match="cannot tell"):
        check_context_allowed(None, config)


def test_unknown_keys_are_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.yaml", "allowedContext: [kind-tremor]\n")
    with pytest.raises(ToolConfigError):
        load_tool_config(path)


def test_wildcards_are_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.yaml", "allowedContexts: ['kind-*']\n")
    with pytest.raises(ToolConfigError, match="exact"):
        load_tool_config(path)


def test_max_nodes_has_a_hard_ceiling(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.yaml", f"nodeFaults:\n  maxNodes: {MAX_NODES_CEILING + 1}\n")
    with pytest.raises(ToolConfigError):
        load_tool_config(path)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_group_or_world_writable_file_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.yaml", "allowedContexts: [kind-tremor]\n")
    path.chmod(0o666)
    with pytest.raises(ToolConfigError, match="writable"):
        load_tool_config(path)


def test_not_a_mapping_is_refused(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.yaml", "- kind-tremor\n")
    with pytest.raises(ToolConfigError, match="mapping"):
        load_tool_config(path)


def test_env_var_overrides_the_default_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(CONFIG_ENV, str(tmp_path / "mine.yaml"))
    assert default_config_path() == tmp_path / "mine.yaml"


def test_default_path_is_under_the_user_config_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CONFIG_ENV, raising=False)
    assert default_config_path().parts[-2:] == ("tremor", "config.yaml")


def test_effective_allowlist_merges_config_and_flags() -> None:
    config = ToolConfig(allowed_contexts=["kind-tremor"])
    assert effective_allowlist(config, ["kind-other"]) == ["kind-other", "kind-tremor"]
    assert effective_allowlist(ToolConfig(), []) == []


def test_extra_protected_namespaces_join_the_built_in_ones(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.yaml", "protectedNamespaces: [monitoring]\n")
    config = load_tool_config(path)
    assert {"kube-system", "monitoring"} <= config.all_protected_namespaces()


def test_chaosd_section_needs_a_ca_file(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.yaml", "chaosd:\n  port: 31768\n")
    with pytest.raises(ToolConfigError):
        load_tool_config(path)


def test_github_runs_are_off_by_default() -> None:
    assert ToolConfig().github_runs is None


def test_github_runs_config_builds_a_run_config(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "config.yaml",
        "githubRuns:\n"
        "  repo: acme/chaos\n"
        "  workflow: tremor-run.yml\n"
        "  project: {owner: acme, number: 7, ownerType: org}\n",
    )

    run_config = load_tool_config(path).github_runs.to_run_config()  # type: ignore[union-attr]

    assert run_config.repo == "acme/chaos"
    assert run_config.ref == "main"
    assert run_config.project is not None
    assert run_config.project.number == 7


@pytest.mark.parametrize(
    "body",
    [
        "githubRuns: {repo: not-a-repo}\n",
        "githubRuns: {repo: a/b, workflow: ../x.yml}\n",
        "githubRuns: {repo: a/b, project: {owner: a, number: 1, ownerType: team}}\n",
    ],
)
def test_github_runs_config_is_checked(tmp_path: Path, body: str) -> None:
    with pytest.raises(ToolConfigError):
        load_tool_config(_write(tmp_path / "config.yaml", body))


def test_github_runs_gate_defaults_to_label(tmp_path: Path) -> None:
    path = _write(tmp_path / "config.yaml", "githubRuns: {repo: acme/chaos}\n")

    settings = load_tool_config(path).github_runs

    assert settings is not None
    assert settings.to_run_config().gate == "label"


def test_github_runs_gate_is_checked(tmp_path: Path) -> None:
    with pytest.raises(ToolConfigError):
        load_tool_config(
            _write(tmp_path / "config.yaml", "githubRuns: {repo: a/b, gate: anyone}\n")
        )


def test_api_group_is_unset_by_default() -> None:
    assert ToolConfig().api_group is None


def test_api_group_is_read_and_checked(tmp_path: Path) -> None:
    good = _write(tmp_path / "good.yaml", "apiGroup: chaos.acme.example\n")
    assert load_tool_config(good).api_group == "chaos.acme.example"
    bad = _write(tmp_path / "bad.yaml", "apiGroup: chaos.k8s.io\n")
    with pytest.raises(ToolConfigError, match="reserved"):
        load_tool_config(bad)


def test_litmus_is_looked_for_in_its_usual_namespace(tmp_path: Path) -> None:
    litmus = ToolConfig().litmus
    assert (litmus.namespace, litmus.service_account) == ("litmus", "tremor-litmus")
    path = _write(tmp_path / "a.yaml", "litmus: {namespace: chaos, serviceAccount: chaos-sa}\n")
    litmus = load_tool_config(path).litmus
    assert (litmus.namespace, litmus.service_account) == ("chaos", "chaos-sa")


@pytest.mark.parametrize("name", ["Not A Name", "a.b", ""])
def test_a_litmus_namespace_must_be_one(tmp_path: Path, name: str) -> None:
    with pytest.raises(ToolConfigError):
        load_tool_config(_write(tmp_path / "a.yaml", f"litmus: {{namespace: '{name}'}}\n"))
