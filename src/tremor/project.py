"""Who owns this copy of Tremor, written down once.

The owner is the GitHub user or organisation that publishes this copy: upstream,
or a fork. Everything owner-bound defaults from it, so a fork sets one value:

- the API group, ``tremor.<owner>.github.io`` (see :mod:`tremor.apigroup`)
- the runner image, ``ghcr.io/<owner>/tremor-runner``
- the source repository, ``https://github.com/<owner>/tremor``

The first found wins: ``$TREMOR_OWNER``, then ``owner`` in the tool config, then
:data:`DEFAULT_OWNER`. The API group can still be set on its own, for a fork that
owns a DNS name and would rather use it.

The project name, ``tremor``, is a constant: it is the same in every fork.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any, Literal

import yaml

#: Upstream's owner. The only place it is written.
DEFAULT_OWNER = "sjgmdcx"
PROJECT = "tremor"
OWNER_ENV = "TREMOR_OWNER"
OWNER_KEY = "owner"

#: GitHub logins: letters, digits and single hyphens, not at either end, up to 39.
_LOGIN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")

OwnerSource = Literal["env", "config", "default"]


class ConfigValueError(ValueError):
    """An owner-bound setting (the owner or the API group) cannot be used."""


class OwnerError(ConfigValueError):
    """The configured owner cannot be used."""


@dataclass(frozen=True)
class ResolvedOwner:
    owner: str
    source: OwnerSource


def validate_owner(owner: str) -> str:
    if not _LOGIN.fullmatch(owner):
        raise OwnerError(
            f"{owner!r} is not a GitHub user or organisation name: letters, digits and "
            "single hyphens, at most 39 characters"
        )
    return owner


def default_api_group(owner: str) -> str:
    return f"{PROJECT}.{owner.lower()}.github.io"


def image_repository(owner: str) -> str:
    """Where the image workflow publishes the runner image for this owner."""
    return f"ghcr.io/{owner.lower()}/{PROJECT}-runner"


def source_repository(owner: str) -> str:
    return f"https://github.com/{owner}/{PROJECT}"


def read_config_keys(path: Path) -> dict[str, Any]:
    """The tool config as a mapping, without validating it. Missing file: empty.

    Refuses a file other users can write, as the full loader does.
    """
    # Imported here: toolconfig imports the schema, which imports this module's users.
    from tremor.toolconfig import writable_by_others

    if not path.exists():
        return {}
    if writable_by_others(path):
        raise OwnerError(
            f"{path} is writable by other users; run chmod go-w {path} before Tremor will use it"
        )
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise OwnerError(f"cannot read tool config {path}: {exc}") from exc
    return data if isinstance(data, dict) else {}


def resolve_owner(
    environ: Mapping[str, str] | None = None, config_path: Path | str | None = None
) -> ResolvedOwner:
    env = os.environ if environ is None else environ
    from_env = env.get(OWNER_ENV, "").strip()
    if from_env:
        try:
            return ResolvedOwner(validate_owner(from_env), "env")
        except OwnerError as exc:
            raise OwnerError(f"${OWNER_ENV}: {exc}") from exc
    path = Path(config_path) if config_path is not None else _config_path(env)
    value = read_config_keys(path).get(OWNER_KEY)
    if value is None:
        return ResolvedOwner(DEFAULT_OWNER, "default")
    if not isinstance(value, str):
        raise OwnerError(f"{OWNER_KEY} in {path} must be a string")
    try:
        return ResolvedOwner(validate_owner(value), "config")
    except OwnerError as exc:
        raise OwnerError(f"{OWNER_KEY} in {path}: {exc}") from exc


def _config_path(environ: Mapping[str, str]) -> Path:
    from tremor.toolconfig import default_config_path

    return default_config_path(environ)


@cache
def _resolved() -> ResolvedOwner:
    return resolve_owner()


def owner() -> str:
    """The owner this process uses. Resolved on first use, then fixed."""
    return _resolved().owner


def resolved_owner() -> ResolvedOwner:
    return _resolved()


def reset_cache() -> None:
    """Forget the resolved owner. For tests."""
    _resolved.cache_clear()
