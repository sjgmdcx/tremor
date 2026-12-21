from __future__ import annotations

import os
from pathlib import Path

import pytest

from tremor import apigroup
from tremor.apigroup import (
    API_GROUP_ENV,
    DEFAULT_API_GROUP,
    ApiGroupError,
    api_group,
    resolve_api_group,
    validate_api_group,
)


def _config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def test_default_is_one_value() -> None:
    assert validate_api_group(DEFAULT_API_GROUP) == DEFAULT_API_GROUP
    assert API_GROUP_ENV == "TREMOR_API_GROUP"


def test_no_config_and_no_env_gives_the_default(tmp_path: Path) -> None:
    resolved = resolve_api_group(environ={}, config_path=tmp_path / "missing.yaml")
    assert (resolved.group, resolved.source) == (DEFAULT_API_GROUP, "default")


def test_config_key_sets_the_group(tmp_path: Path) -> None:
    path = _config(tmp_path, "apiGroup: chaos.acme.example\n")
    resolved = resolve_api_group(environ={}, config_path=path)
    assert (resolved.group, resolved.source) == ("chaos.acme.example", "config")


def test_env_overrides_the_config(tmp_path: Path) -> None:
    path = _config(tmp_path, "apiGroup: chaos.acme.example\n")
    resolved = resolve_api_group(environ={API_GROUP_ENV: "tremor.acme.dev"}, config_path=path)
    assert (resolved.group, resolved.source) == ("tremor.acme.dev", "env")
    assert resolved.config_group == "chaos.acme.example"


def test_empty_env_is_ignored(tmp_path: Path) -> None:
    path = _config(tmp_path, "apiGroup: chaos.acme.example\n")
    resolved = resolve_api_group(environ={API_GROUP_ENV: "  "}, config_path=path)
    assert resolved.source == "config"


def test_config_path_comes_from_tremor_config(tmp_path: Path) -> None:
    path = _config(tmp_path, "apiGroup: chaos.acme.example\n")
    resolved = resolve_api_group(environ={"TREMOR_CONFIG": str(path)})
    assert resolved.group == "chaos.acme.example"


def test_other_config_keys_are_not_validated_here(tmp_path: Path) -> None:
    path = _config(tmp_path, "apiGroup: chaos.acme.example\nnotAKey: 1\n")
    assert resolve_api_group(environ={}, config_path=path).group == "chaos.acme.example"


def test_bad_group_in_env_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ApiGroupError, match=API_GROUP_ENV):
        resolve_api_group(environ={API_GROUP_ENV: "Tremor"}, config_path=tmp_path / "x")


def test_bad_group_in_config_is_refused(tmp_path: Path) -> None:
    path = _config(tmp_path, "apiGroup: no_dots\n")
    with pytest.raises(ApiGroupError, match="apiGroup"):
        resolve_api_group(environ={}, config_path=path)


@pytest.mark.skipif(os.name != "posix", reason="file modes")
def test_config_writable_by_others_is_refused(tmp_path: Path) -> None:
    path = _config(tmp_path, "apiGroup: chaos.acme.example\n")
    path.chmod(0o666)
    with pytest.raises(ApiGroupError, match="writable"):
        resolve_api_group(environ={}, config_path=path)


@pytest.mark.parametrize(
    "group",
    [
        "tremor.acme.example",
        "chaos.platform.acme.co.uk",
        "tremor.x-k8s.io",
        "a1.b2",
    ],
)
def test_valid_groups(group: str) -> None:
    assert validate_api_group(group) == group


@pytest.mark.parametrize(
    ("group", "reason"),
    [
        ("tremor", "dot"),
        ("", "empty"),
        ("Tremor.Acme.Example", "lower-case"),
        ("tremor..acme", "DNS"),
        ("-tremor.acme", "DNS"),
        ("tremor.acme.", "DNS"),
        ("tremor/acme.io", "DNS"),
        ("chaos.k8s.io", "reserved"),
        ("k8s.io", "reserved"),
        ("tremor.kubernetes.io", "reserved"),
        ("a" * 64 + ".example", "63"),
        (".".join(["abcdefghij"] * 22), "long"),
    ],
)
def test_invalid_groups(group: str, reason: str) -> None:
    with pytest.raises(ApiGroupError, match=reason):
        validate_api_group(group)


def test_api_group_is_resolved_once_per_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(API_GROUP_ENV, "first.acme.example")
    assert api_group() == "first.acme.example"
    monkeypatch.setenv(API_GROUP_ENV, "second.acme.example")
    assert api_group() == "first.acme.example"
    apigroup.reset_cache()
    assert api_group() == "second.acme.example"
