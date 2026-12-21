"""The project owner: one value that the API group, image and source default from."""

from __future__ import annotations

from pathlib import Path

import pytest

from tremor import apigroup, project
from tremor.apigroup import API_GROUP_ENV, resolve_api_group
from tremor.project import (
    DEFAULT_OWNER,
    OWNER_ENV,
    default_api_group,
    image_repository,
    resolve_owner,
    source_repository,
    validate_owner,
)


def _config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def test_defaults_derive_from_the_owner() -> None:
    assert default_api_group("Acme") == "tremor.acme.github.io"
    assert image_repository("Acme") == "ghcr.io/acme/tremor-runner"
    assert source_repository("Acme") == "https://github.com/Acme/tremor"
    assert default_api_group(DEFAULT_OWNER) == apigroup.DEFAULT_API_GROUP


def test_owner_from_env_then_config_then_default(tmp_path: Path) -> None:
    missing = tmp_path / "missing.yaml"
    assert resolve_owner(environ={}, config_path=missing).owner == DEFAULT_OWNER
    path = _config(tmp_path, "owner: acme\n")
    assert resolve_owner(environ={}, config_path=path).owner == "acme"
    resolved = resolve_owner(environ={OWNER_ENV: "globex"}, config_path=path)
    assert (resolved.owner, resolved.source) == ("globex", "env")


def test_group_defaults_from_the_owner(tmp_path: Path) -> None:
    path = _config(tmp_path, "owner: acme\n")
    resolved = resolve_api_group(environ={}, config_path=path)
    assert (resolved.group, resolved.source) == ("tremor.acme.github.io", "owner")


def test_explicit_group_wins_over_the_owner(tmp_path: Path) -> None:
    path = _config(tmp_path, "owner: acme\napiGroup: chaos.acme.example\n")
    assert resolve_api_group(environ={}, config_path=path).group == "chaos.acme.example"
    env = {API_GROUP_ENV: "tremor.globex.example"}
    assert resolve_api_group(environ=env, config_path=path).group == "tremor.globex.example"


@pytest.mark.parametrize("owner", ["acme", "Acme-Corp", "a1"])
def test_valid_owners(owner: str) -> None:
    assert validate_owner(owner) == owner


@pytest.mark.parametrize("owner", ["", "-acme", "acme-", "ac_me", "acme.io", "a" * 40, "ac--me"])
def test_invalid_owners(owner: str) -> None:
    with pytest.raises(project.OwnerError):
        validate_owner(owner)


def test_bad_owner_in_env_is_refused(tmp_path: Path) -> None:
    with pytest.raises(project.OwnerError, match=OWNER_ENV):
        resolve_owner(environ={OWNER_ENV: "ac_me"}, config_path=tmp_path / "x")


def test_owner_is_resolved_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(OWNER_ENV, "acme")
    project.reset_cache()
    assert project.owner() == "acme"
    monkeypatch.setenv(OWNER_ENV, "globex")
    assert project.owner() == "acme"
