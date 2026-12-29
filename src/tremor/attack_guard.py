"""Checks that must pass before an attack-step experiment may run.

An attack step is only allowed where it cannot reach anything real. The probes are run
by pods inside the decoy namespace, and by a control pod in another namespace that is
not cut off. For every target, isolation is shown only when:

* the decoy probe could not reach it, and the probe could resolve its name, and
* the control probe could reach it, so the target is known to be alive, and
* the control probe could resolve its name too.

An unresolvable name never counts as isolated. Each check fails closed.

* :func:`check_decoy_namespace` passes only for a namespace that carries the
  ``<api group>/attack-range=decoys`` label and is not a protected system namespace.

This module only judges probe results. The pods are run by :mod:`tremor.attack_probe_pod`,
so the judgement can be tested without a cluster.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

#: Namespaces a decoy must never be, whatever their labels say.
PROTECTED_NAMESPACES = frozenset({"default", "kube-system", "kube-public", "kube-node-lease"})
#: The label key, after the API group, that marks a namespace as a decoy range.
ATTACK_RANGE_LABEL = "attack-range"
ATTACK_RANGE_VALUE = "decoys"
#: The only statuses a probe may report.
PROBE_STATUSES = frozenset({"reachable", "unreachable", "unresolved"})


class GuardError(Exception):
    """A check failed, so the attack step must not run. The message says why."""


@dataclass(frozen=True)
class Probe:
    """One attempt to connect to ``host:port`` from a probe pod."""

    name: str
    host: str
    port: int
    status: str


@dataclass(frozen=True)
class IsolationResult:
    """The outcome of :func:`check_isolation`."""

    ok: bool
    reached: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    unproven: list[str] = field(default_factory=list)

    def describe(self) -> str:
        if self.ok:
            return "every target was cut off from the decoy and reached from the control"
        parts = []
        if self.reached:
            parts.append("reached " + ", ".join(self.reached))
        if self.unresolved:
            parts.append("could not resolve " + ", ".join(self.unresolved))
        if self.unproven:
            parts.append("control could not reach " + ", ".join(self.unproven))
        if not parts:
            parts.append("no isolation probes were run")
        return "; ".join(parts) + ", so isolation is not shown and the steps must not run"


def check_isolation(decoy: Sequence[Probe], control: Sequence[Probe]) -> IsolationResult:
    """Judge the decoy and control probes, target by target. See the module docstring."""
    if not decoy:
        return IsolationResult(ok=False)
    control_by_name = {probe.name: probe for probe in control}
    reached: list[str] = []
    unresolved: list[str] = []
    unproven: list[str] = []
    for probe in decoy:
        ctl = control_by_name.get(probe.name)
        if probe.status == "unresolved" or (ctl is not None and ctl.status == "unresolved"):
            unresolved.append(probe.name)
            continue
        if probe.status == "reachable":
            reached.append(probe.name)
        if ctl is None or ctl.status != "reachable":
            unproven.append(probe.name)
    ok = not (reached or unresolved or unproven)
    return IsolationResult(ok=ok, reached=reached, unresolved=unresolved, unproven=unproven)


def parse_probe_output(text: str, targets: Sequence[tuple[str, str, int]]) -> list[Probe]:
    """Read one JSON line per target from a probe pod's log. Every target must have a line."""
    statuses: dict[str, str] = {}
    for line in filter(None, (part.strip() for part in text.splitlines())):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            raise GuardError(f"probe output is not JSON: {line[:80]!r}") from exc
        status = str(entry.get("status", ""))
        if status not in PROBE_STATUSES:
            raise GuardError(f"probe reported an unknown status {status!r}")
        statuses[str(entry.get("name", ""))] = status
    probes: list[Probe] = []
    for name, host, port in targets:
        if name not in statuses:
            raise GuardError(f"no result for {name} from the probe, so isolation is not shown")
        probes.append(Probe(name=name, host=host, port=port, status=statuses[name]))
    return probes


def check_decoy_namespace(name: str, labels: Mapping[str, str], *, api_group: str) -> None:
    """Raise :class:`GuardError` unless ``name`` is a labelled decoy namespace.

    A protected system namespace is refused even if it carries the label.
    """
    if name in PROTECTED_NAMESPACES:
        raise GuardError(f"{name} is a protected namespace and cannot be a decoy range")
    key = f"{api_group}/{ATTACK_RANGE_LABEL}"
    if labels.get(key) != ATTACK_RANGE_VALUE:
        raise GuardError(f"namespace {name} needs the label {key}={ATTACK_RANGE_VALUE}")
