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

import socket
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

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


#: Opens a TCP connection and reports whether it succeeded, within ``timeout`` seconds.
Connect = Callable[[str, int, float], bool]


def tcp_connect(host: str, port: int, timeout: float) -> bool:
    """True if a TCP connection to ``host:port`` succeeds. Any failure means unreachable."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe_targets(
    targets: Sequence[tuple[str, str, int]],
    connect: Connect = tcp_connect,
    *,
    timeout: float = 3.0,
    log: Any = None,
) -> list[tuple[str, bool]]:
    """Try each ``(name, host, port)`` from where the steps will run.

    Returns ``(name, reachable)`` pairs for :func:`check_isolation`. A connect that
    raises is treated as unreachable, so a probe that cannot run never passes isolation.
    """
    results: list[tuple[str, bool]] = []
    for name, host, port in targets:
        try:
            reachable = bool(connect(host, port, timeout))
        except OSError:
            reachable = False
        if log is not None:
            log.record(
                source="probe",
                destination=host,
                port=port,
                result="reachable" if reachable else "unreachable",
            )
        results.append((name, reachable))
    return results


def check_decoy_namespace(name: str, labels: Mapping[str, str], *, api_group: str) -> None:
    """Raise :class:`GuardError` unless ``name`` is a labelled decoy namespace.

    A protected system namespace is refused even if it carries the label.
    """
    if name in PROTECTED_NAMESPACES:
        raise GuardError(f"{name} is a protected namespace and cannot be a decoy range")
    key = f"{api_group}/{ATTACK_RANGE_LABEL}"
    if labels.get(key) != ATTACK_RANGE_VALUE:
        raise GuardError(f"namespace {name} needs the label {key}={ATTACK_RANGE_VALUE}")
