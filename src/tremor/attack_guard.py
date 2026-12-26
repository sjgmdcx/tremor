"""Checks that must pass before an attack-step experiment may run.

An attack step is only allowed where it cannot reach anything real. Two checks
come first, and each fails closed:

* :func:`check_isolation` takes the result of probing each target from the place
  the steps will run. It passes only when at least one target was probed and none
  of them answered.
* :func:`check_decoy_namespace` passes only for a namespace that carries the
  ``<api group>/attack-range=decoys`` label and is not a protected system namespace.

The probes themselves are run by the caller. These functions only judge the result,
so they can be tested without a cluster or a network.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

#: Namespaces a decoy must never be, whatever their labels say.
PROTECTED_NAMESPACES = frozenset({"default", "kube-system", "kube-public", "kube-node-lease"})
#: The label key, after the API group, that marks a namespace as a decoy range.
ATTACK_RANGE_LABEL = "attack-range"
ATTACK_RANGE_VALUE = "decoys"


class GuardError(Exception):
    """A check failed, so the attack step must not run. The message says why."""


@dataclass(frozen=True)
class IsolationResult:
    """The outcome of :func:`check_isolation`."""

    ok: bool
    reached: list[str] = field(default_factory=list)

    def describe(self) -> str:
        if not self.ok and self.reached:
            return "reached " + ", ".join(self.reached) + ", so the steps must not run"
        if not self.ok:
            return "no isolation probes were run, so isolation is not shown"
        return "nothing reachable"


def check_isolation(probes: Sequence[tuple[str, bool]]) -> IsolationResult:
    """Pass only if at least one target was probed and none of them were reachable.

    Each probe is ``(target, reachable)``. ``reachable`` is True when the connection
    succeeded from the place the steps will run.
    """
    if not probes:
        return IsolationResult(ok=False)
    reached = [target for target, reachable in probes if reachable]
    return IsolationResult(ok=not reached, reached=reached)


def check_decoy_namespace(name: str, labels: Mapping[str, str], *, api_group: str) -> None:
    """Raise :class:`GuardError` unless ``name`` is a labelled decoy namespace.

    A protected system namespace is refused even if it carries the label.
    """
    if name in PROTECTED_NAMESPACES:
        raise GuardError(f"{name} is a protected namespace and cannot be a decoy range")
    key = f"{api_group}/{ATTACK_RANGE_LABEL}"
    if labels.get(key) != ATTACK_RANGE_VALUE:
        raise GuardError(f"namespace {name} needs the label {key}={ATTACK_RANGE_VALUE}")
