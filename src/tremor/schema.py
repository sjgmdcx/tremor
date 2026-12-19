"""Experiment file schema (``tremor/v1alpha1``).

Experiment files are YAML, camelCase on disk, validated with Pydantic. The
schema is engine-neutral: nothing here names Kubernetes client calls or
any vendor's attack types, so the same file can run on any engine that supports
the fault.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from tremor.sensitivity import INTERNAL, level

API_VERSION = "tremor/v1alpha1"

#: Hard ceiling on a single experiment's fault window.
MAX_DURATION_SECONDS = 3600
#: Hard ceiling on pods touched in one experiment. Deliberately small.
MAX_PODS_CEILING = 10
#: Namespaces Tremor refuses to target.
PROTECTED_NAMESPACES = frozenset({"kube-system", "kube-public", "kube-node-lease"})

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
DnsLabel = Annotated[
    str,
    StringConstraints(pattern=r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$"),
]

_HOST_RE = re.compile(r"[a-z0-9_.:\-]+")
_DURATION_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


class ExperimentLoadError(Exception):
    """The file could not be read or is not a YAML mapping."""


class _Model(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
        frozen=True,
    )


class Metadata(_Model):
    name: DnsLabel
    description: str | None = None


class HttpProbe(_Model):
    type: Literal["http"]
    name: DnsLabel
    url: NonBlank = level(INTERNAL)
    method: Literal["GET", "HEAD"] = "GET"
    expect_status: int = Field(default=200, ge=100, le=599)
    timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    #: Failures allowed while the fault is active before the run is refuted.
    tolerated_failures: int = Field(default=0, ge=0, le=1000)


class PrometheusProbe(_Model):
    type: Literal["prometheus"]
    name: DnsLabel
    url: NonBlank = level(INTERNAL)
    query: NonBlank = level(INTERNAL)
    comparator: Literal["<", "<=", ">", ">=", "=="]
    threshold: float
    timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    #: Failures allowed while the fault is active before the run is refuted.
    tolerated_failures: int = Field(default=0, ge=0, le=1000)


Probe = Annotated[HttpProbe | PrometheusProbe, Field(discriminator="type")]


def _host_shape_ok(host: str) -> bool:
    if ":" not in host:
        return True
    try:  # a colon is only valid in an IPv6 literal, never as a port separator
        ipaddress.IPv6Address(host)
    except ValueError:
        return False
    return True


def _probe_host(url: str) -> str:
    """Return the lower-cased host of a probe URL, or raise ValueError."""
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # noqa: B018 (raises ValueError on a bad port)
    except ValueError as exc:
        raise ValueError(f"invalid probe URL {url!r}: {exc}") from exc
    if parts.scheme not in {"http", "https"}:
        raise ValueError(f"probe URL {url!r} must use http or https")
    if not host:
        raise ValueError(f"probe URL {url!r} has no host")
    if parts.username is not None or parts.password is not None:
        raise ValueError(f"probe URL {url!r} must not contain credentials")
    return host.lower()


class SteadyState(_Model):
    #: Hosts the probes may call. Every probe URL host must be listed, so loopback,
    #: link-local and cloud metadata addresses are only reachable when named here.
    allowed_hosts: list[str] = level(INTERNAL, default_factory=list)
    probes: list[Probe] = Field(default_factory=list)
    #: How often probes run while the fault is active.
    interval_seconds: int = Field(default=5, ge=1, le=300)

    @field_validator("allowed_hosts")
    @classmethod
    def _bare_hostnames(cls, hosts: list[str]) -> list[str]:
        cleaned: list[str] = []
        for raw in hosts:
            host = raw.strip().lower()
            if not host or not _HOST_RE.fullmatch(host) or not _host_shape_ok(host):
                raise ValueError(
                    f"allowedHosts entry {raw!r} must be a bare hostname or IP address "
                    "(no scheme, port, path or wildcard)"
                )
            cleaned.append(host)
        return cleaned

    @model_validator(mode="after")
    def _probe_hosts_allowed(self) -> SteadyState:
        allowed = set(self.allowed_hosts)
        for probe in self.probes:
            host = _probe_host(probe.url)
            if host not in allowed:
                raise ValueError(
                    f"probe {probe.name!r} calls host {host!r}, which is not in "
                    "steadyState.allowedHosts"
                )
        return self

    @field_validator("probes")
    @classmethod
    def _unique_names(cls, probes: list[HttpProbe | PrometheusProbe]) -> list[Any]:
        names = [p.name for p in probes]
        if len(names) != len(set(names)):
            raise ValueError("probe names must be unique")
        return probes


class PodDeleteFault(_Model):
    """Delete pods and let their controller replace them."""

    type: Literal["pod-delete"]
    grace_period_seconds: int | None = Field(default=None, ge=0, le=300)


# A discriminated union with one member today; more fault types will join it.
Fault = Annotated[PodDeleteFault, Field(discriminator="type")]


class BlastRadius(_Model):
    namespace: DnsLabel
    label_selector: NonBlank
    max_pods: int = Field(default=1, ge=1, le=MAX_PODS_CEILING)

    @field_validator("namespace")
    @classmethod
    def _not_protected(cls, value: str) -> str:
        if value in PROTECTED_NAMESPACES:
            raise ValueError(f"namespace {value!r} is protected and cannot be targeted")
        return value


class Restore(_Model):
    #: How long to wait for the blast radius to return to its baseline.
    timeout_seconds: int = Field(default=120, ge=1, le=MAX_DURATION_SECONDS)


class AbortCondition(_Model):
    probe: DnsLabel
    consecutive_failures: int = Field(default=1, ge=1, le=100)


def parse_duration(value: object) -> int:
    """Turn ``90``, ``"90s"``, ``"2m"`` or ``"1m30s"`` into whole seconds."""
    if isinstance(value, bool):
        raise ValueError("duration must be a number of seconds or a string like '2m'")
    if isinstance(value, int):
        seconds = value
    elif isinstance(value, str):
        match = _DURATION_RE.fullmatch(value.strip())
        if not value.strip() or match is None:
            raise ValueError(f"cannot parse duration {value!r}; use forms like 45s, 2m, 1m30s")
        h, m, s = (int(g) if g else 0 for g in match.groups())
        seconds = h * 3600 + m * 60 + s
    else:
        raise ValueError("duration must be a number of seconds or a string like '2m'")
    if seconds <= 0:
        raise ValueError("duration must be positive")
    if seconds > MAX_DURATION_SECONDS:
        raise ValueError(f"duration must not exceed {MAX_DURATION_SECONDS} seconds")
    return seconds


class Experiment(_Model):
    api_version: Literal["tremor/v1alpha1"]
    kind: Literal["Experiment"]
    metadata: Metadata
    hypothesis: NonBlank
    steady_state: SteadyState = Field(default_factory=SteadyState)
    fault: Fault
    blast_radius: BlastRadius
    abort_conditions: list[AbortCondition] = Field(default_factory=list)
    restore: Restore = Field(default_factory=Restore)
    duration_seconds: int = Field(alias="duration")

    @field_validator("duration_seconds", mode="before")
    @classmethod
    def _parse_duration(cls, value: object) -> int:
        return parse_duration(value)

    @model_validator(mode="after")
    def _abort_conditions_reference_probes(self) -> Experiment:
        known = {p.name for p in self.steady_state.probes}
        for cond in self.abort_conditions:
            if cond.probe not in known:
                raise ValueError(f"abort condition references unknown probe {cond.probe!r}")
        return self


def parse_experiment(text: str) -> Experiment:
    """Parse and validate experiment YAML.

    Raises :class:`ExperimentLoadError` for unreadable YAML and
    :class:`pydantic.ValidationError` for a well-formed file that breaks the schema.
    """
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ExperimentLoadError(f"not valid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ExperimentLoadError("experiment file must be a YAML mapping")
    return Experiment.model_validate(data)


def load_experiment(path: Path | str) -> Experiment:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise ExperimentLoadError(f"cannot read {path}: {exc}") from exc
    return parse_experiment(text)
