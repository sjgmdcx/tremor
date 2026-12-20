"""Tremor's own tool config, kept apart from experiment files.

Experiment files say what to break. The tool config says where Tremor may break
things at all, and it belongs to whoever operates Tremor, not to whoever writes
the experiment. It lives at ``$TREMOR_CONFIG`` or ``~/.config/tremor/config.yaml``:

.. code-block:: yaml

    allowedContexts: [kind-tremor]     # exact kubeconfig context names, default none
    protectedNamespaces: [monitoring]  # added to kube-system, kube-public, kube-node-lease
    nodeFaults:
      maxNodes: 1                      # operator cap on nodes per run, 1 to 3
    controlPlaneFaults:                # off unless enabled here
      enabled: false
      maxDurationSeconds: 120          # 10 to 600
    chaosd:                            # only needed for host-stress faults
      port: 31768
      caFile: /etc/tremor/chaosd-ca.pem
      certFile: /etc/tremor/client.pem # optional, for chaosd's mTLS mode
      keyFile: /etc/tremor/client-key.pem
      serverName: chaosd.chaos-mesh.org  # the default
    githubRuns:                        # only for GitHub-hosted runs from the MCP server
      repo: acme/chaos                 # private repository holding the run workflow
      workflow: tremor-run.yml
      ref: main
      project: {owner: acme, ownerType: org, number: 7}   # optional
      gate: label                      # or environment (required reviewers)

The allowlist is shared. Node faults and the MCP run tool both refuse a context
that is not on it. A missing file means an empty allowlist, so nothing is allowed.
A file that other users can write to is refused, because anyone who can edit it
can widen the allowlist.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic.alias_generators import to_camel

from tremor.github_runs import GitHubRunConfig, ProjectConfig
from tremor.schema import (
    MAX_CONTROL_PLANE_DURATION_SECONDS,
    MAX_NODES_CEILING,
    PROTECTED_NAMESPACES,
    Experiment,
)

CONFIG_ENV = "TREMOR_CONFIG"
__all__ = ["CONFIG_ENV", "MAX_NODES_CEILING"]


class ToolConfigError(Exception):
    """The tool config could not be read or is invalid."""


class ContextNotAllowedError(Exception):
    """The kube context is not on the tool config's allowlist."""


class _Model(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", frozen=True
    )


class ControlPlaneNotAllowedError(Exception):
    """The tool config does not allow this control-plane fault."""


class ControlPlaneFaultConfig(_Model):
    """Control-plane faults are refused unless an operator turns them on here."""

    enabled: bool = False
    max_duration_seconds: int = Field(default=120, ge=10, le=MAX_CONTROL_PLANE_DURATION_SECONDS)


class NodeFaultConfig(_Model):
    max_nodes: int = Field(default=1, ge=1, le=MAX_NODES_CEILING)


class ChaosdConfig(_Model):
    """How to reach chaosd on each node. HTTPS only: chaosd's plain HTTP mode has no auth."""

    port: int = Field(default=31768, ge=1, le=65535)
    ca_file: str = Field(min_length=1)
    cert_file: str | None = None
    key_file: str | None = None
    #: Name the server certificate is checked against. Chaos Mesh's chaosd setup issues
    #: certificates for this name and connects by IP address.
    server_name: str | None = "chaosd.chaos-mesh.org"
    timeout_seconds: float = Field(default=10.0, gt=0, le=60)


class GitHubProjectSettings(_Model):
    owner: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*$")
    number: int = Field(ge=1)
    owner_type: Literal["org", "user"] = "org"
    status_field: str = Field(default="Status", min_length=1, max_length=100)


class GitHubRunSettings(_Model):
    """Where GitHub-hosted runs are requested. Off unless this section is present."""

    repo: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
    workflow: str = Field(default="tremor-run.yml", pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    ref: str = Field(default="main", pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
    project: GitHubProjectSettings | None = None
    #: label works on every plan. environment needs required reviewers, which GitHub
    #: offers in private repositories only on Enterprise.
    gate: Literal["label", "environment"] = "label"

    def to_run_config(self) -> GitHubRunConfig:
        project = (
            ProjectConfig(
                owner=self.project.owner,
                number=self.project.number,
                owner_type=self.project.owner_type,
                status_field=self.project.status_field,
            )
            if self.project is not None
            else None
        )
        return GitHubRunConfig(
            repo=self.repo, workflow=self.workflow, ref=self.ref, project=project, gate=self.gate
        )


class ToolConfig(_Model):
    allowed_contexts: list[str] = Field(default_factory=list)
    protected_namespaces: list[str] = Field(default_factory=list)
    node_faults: NodeFaultConfig = Field(default_factory=NodeFaultConfig)
    control_plane_faults: ControlPlaneFaultConfig = Field(default_factory=ControlPlaneFaultConfig)
    chaosd: ChaosdConfig | None = None
    github_runs: GitHubRunSettings | None = None

    @field_validator("allowed_contexts")
    @classmethod
    def _exact_names(cls, names: list[str]) -> list[str]:
        for name in names:
            if not name.strip() or any(c in name for c in "*?[]"):
                raise ValueError(f"allowedContexts entry {name!r} must be an exact context name")
        return names

    def all_protected_namespaces(self) -> frozenset[str]:
        return PROTECTED_NAMESPACES | frozenset(self.protected_namespaces)


def default_config_path() -> Path:
    env = os.environ.get(CONFIG_ENV)
    if env:
        return Path(env)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "tremor" / "config.yaml"


def load_tool_config(path: Path | str | None = None) -> ToolConfig:
    """Load the tool config. A missing file gives the defaults: nothing allowed."""
    p = Path(path) if path is not None else default_config_path()
    if not p.exists():
        return ToolConfig()
    if os.name == "posix":
        mode = p.stat().st_mode
        if mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ToolConfigError(
                f"{p} is writable by other users; run chmod go-w {p} before Tremor will use it"
            )
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ToolConfigError(f"cannot read tool config {p}: {exc}") from exc
    if data is None:
        return ToolConfig()
    if not isinstance(data, dict):
        raise ToolConfigError(f"tool config {p} must be a YAML mapping")
    try:
        return ToolConfig.model_validate(data)
    except ValidationError as exc:
        raise ToolConfigError(f"invalid tool config {p}: {exc}") from exc


def check_context_allowed(context: str | None, config: ToolConfig) -> None:
    """Raise :class:`ContextNotAllowedError` unless ``context`` is on the allowlist."""
    if context is None:
        raise ContextNotAllowedError(
            "cannot tell which kube context this run would use, so it is refused"
        )
    if context not in config.allowed_contexts:
        raise ContextNotAllowedError(
            f"context {context!r} is not on the allowlist in Tremor's tool config "
            f"({default_config_path()}); add it to allowedContexts to allow it"
        )


def check_control_plane_allowed(experiment: Experiment, config: ToolConfig) -> None:
    """Raise :class:`ControlPlaneNotAllowedError` unless the tool config opts in."""
    cp = config.control_plane_faults
    if not cp.enabled:
        raise ControlPlaneNotAllowedError(
            "control-plane faults are off; set controlPlaneFaults.enabled: true in Tremor's "
            f"tool config ({default_config_path()}) to allow them"
        )
    if experiment.duration_seconds > cp.max_duration_seconds:
        raise ControlPlaneNotAllowedError(
            f"duration {experiment.duration_seconds}s is over the tool config's "
            f"controlPlaneFaults.maxDurationSeconds={cp.max_duration_seconds}"
        )


def effective_allowlist(config: ToolConfig, extra: Iterable[str]) -> list[str]:
    """The tool config's contexts plus any given on the command line, sorted."""
    return sorted(set(config.allowed_contexts) | set(extra))
