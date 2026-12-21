"""The API group of Tremor's custom resources, resolved in one place.

Experiments and approvals are Kubernetes resources in an API group, and the
group must be a DNS name its owner controls. Upstream uses
:data:`DEFAULT_API_GROUP`. A fork sets its own, without editing code, in one of
two ways. The first found wins:

1. ``$TREMOR_API_GROUP``
2. ``apiGroup`` in the tool config (``$TREMOR_CONFIG``, else
   ``~/.config/tremor/config.yaml``)

Every place that builds an ``apiVersion``, a CRD, an RBAC rule, a label or an
API call asks :func:`api_group`. It is resolved once per process, so a runner and
the Jobs it starts cannot drift apart mid-run; the runner also passes its group
to each Job explicitly.

Set the group once, before installing the CRDs. Kubernetes treats another group
as another resource, so changing it later leaves the existing Experiments and
approvals behind under the old group. docs/fork-guide.md says how to migrate.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal

import yaml

#: Upstream's group. Change this one value to move upstream to another domain.
DEFAULT_API_GROUP = "tremor.sjgmdcx.github.io"
API_GROUP_ENV = "TREMOR_API_GROUP"
CONFIG_KEY = "apiGroup"

#: The longest plural, which prefixes the group in the CRD name (max 253).
_LONGEST_CRD_PREFIX = "experimentapprovals."
MAX_LENGTH = 253 - len(_LONGEST_CRD_PREFIX)
_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
#: Kubernetes reserves these for groups that went through its API review.
_RESERVED = ("k8s.io", "kubernetes.io")

Source = Literal["env", "config", "default"]


class ApiGroupError(ValueError):
    """The configured API group cannot be used."""


@dataclass(frozen=True)
class ResolvedGroup:
    group: str
    source: Source
    #: The config file's apiGroup, if it set one, even when the env var won.
    config_group: str | None = None
    config_path: Path | None = None


def validate_api_group(group: str) -> str:
    """Return ``group`` if it can name a CRD group, else raise :class:`ApiGroupError`."""
    if not group:
        raise ApiGroupError("the API group is empty")
    if group != group.lower():
        raise ApiGroupError(f"{group!r} must be lower-case")
    if "." not in group:
        raise ApiGroupError(
            f"{group!r} needs a dot: CRD groups are DNS names, such as tremor.example.com"
        )
    if len(group) > MAX_LENGTH:
        raise ApiGroupError(
            f"{group!r} is too long: at most {MAX_LENGTH} characters, so the CRD name "
            f"{_LONGEST_CRD_PREFIX}<group> fits in 253"
        )
    for label in group.split("."):
        if len(label) > 63:
            raise ApiGroupError(f"{group!r}: each part must be at most 63 characters")
        if not _LABEL.fullmatch(label):
            raise ApiGroupError(
                f"{group!r} is not a DNS name: use lower-case letters, digits, '-' and '.'"
            )
    for reserved in _RESERVED:
        if group == reserved or group.endswith("." + reserved):
            raise ApiGroupError(
                f"{group!r} is reserved: Kubernetes keeps *.{reserved} for its own APIs"
            )
    return group


def _config_group(path: Path) -> str | None:
    # Imported here: toolconfig imports the schema, which imports this module's users.
    from tremor.toolconfig import writable_by_others

    if not path.exists():
        return None
    if writable_by_others(path):
        raise ApiGroupError(
            f"{path} is writable by other users; run chmod go-w {path} before Tremor will use it"
        )
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ApiGroupError(f"cannot read tool config {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get(CONFIG_KEY) is None:
        return None
    value = data[CONFIG_KEY]
    if not isinstance(value, str):
        raise ApiGroupError(f"{CONFIG_KEY} in {path} must be a string")
    try:
        return validate_api_group(value)
    except ApiGroupError as exc:
        raise ApiGroupError(f"{CONFIG_KEY} in {path}: {exc}") from exc


def resolve_api_group(
    environ: Mapping[str, str] | None = None, config_path: Path | str | None = None
) -> ResolvedGroup:
    """Work out the group from the environment, the tool config and the default.

    Only the ``apiGroup`` key is read here, so an unrelated mistake elsewhere in
    the config does not stop ``tremor validate`` or ``tremor crds``.
    """
    from tremor.toolconfig import default_config_path

    env = os.environ if environ is None else environ
    path = Path(config_path) if config_path is not None else default_config_path(env)
    from_config = _config_group(path)
    from_env = env.get(API_GROUP_ENV, "").strip()
    if from_env:
        try:
            validate_api_group(from_env)
        except ApiGroupError as exc:
            raise ApiGroupError(f"${API_GROUP_ENV}: {exc}") from exc
        return ResolvedGroup(from_env, "env", from_config, path)
    if from_config is not None:
        return ResolvedGroup(from_config, "config", from_config, path)
    return ResolvedGroup(DEFAULT_API_GROUP, "default", None, path)


@cache
def _resolved() -> ResolvedGroup:
    return resolve_api_group()


def api_group() -> str:
    """The group this process uses. Resolved on first use, then fixed."""
    return _resolved().group


def resolved_api_group() -> ResolvedGroup:
    """The group with where it came from, as :func:`api_group` resolved it."""
    return _resolved()


def reset_cache() -> None:
    """Forget the resolved group. For tests."""
    _resolved.cache_clear()
