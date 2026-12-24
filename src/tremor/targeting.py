"""Which pods a blast radius means, as a selector the API server and Chaos Mesh understand.

A blast radius names its pods by label or by workload, and can exclude some by label.
Everything that lists those pods, from the engines to the probes, goes through
:func:`resolve`, so they all agree on which pods they are.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from tremor.engines.base import EngineError, describe_error
from tremor.schema import BlastRadius, Workload


@dataclass(frozen=True)
class Term:
    """One condition of a Kubernetes label selector."""

    key: str
    #: ``In``, ``NotIn``, ``Exists`` or ``DoesNotExist``.
    operator: str
    values: tuple[str, ...] = ()

    def matches(self, labels: Mapping[str, str]) -> bool:
        if self.operator == "In":
            return labels.get(self.key) in self.values
        if self.operator == "NotIn":  # also true of a pod without the label
            return labels.get(self.key) not in self.values
        return (self.key in labels) == (self.operator == "Exists")

    def __str__(self) -> str:
        """In the form list calls take."""
        if self.operator in {"In", "NotIn"}:
            if len(self.values) == 1:
                return f"{self.key}{'=' if self.operator == 'In' else '!='}{self.values[0]}"
            return f"{self.key} {self.operator.lower()} ({','.join(self.values)})"
        return self.key if self.operator == "Exists" else f"!{self.key}"

    def as_expression(self) -> dict[str, Any]:
        """As an entry of ``matchExpressions``."""
        values = {"values": list(self.values)} if self.values else {}
        return {"key": self.key, "operator": self.operator, **values}


def matches_labels(wanted: Mapping[str, str], labels: Mapping[str, str]) -> bool:
    """Whether a Service with the selector ``wanted`` picks a pod with ``labels``."""
    return all(labels.get(key) == value for key, value in wanted.items())


def selector_terms(selector: Any) -> tuple[Term, ...]:
    """The conditions of a ``LabelSelector`` read from the API. None means every object."""
    labels = getattr(selector, "match_labels", None) or {}
    return (
        *(Term(key, "In", (value,)) for key, value in sorted(labels.items())),
        *(
            Term(expr.key, expr.operator, tuple(expr.values or ()))
            for expr in getattr(selector, "match_expressions", None) or []
        ),
    )


def exclusion_terms(radius: BlastRadius) -> tuple[Term, ...]:
    """The conditions that leave out every pod with one of ``excludeLabels``."""
    terms = []
    for label in radius.exclude_labels:
        key, is_pair, value = label.partition("=")
        terms.append(Term(key, "NotIn", (value,)) if is_pair else Term(key, "DoesNotExist"))
    return tuple(terms)


def opt_in_terms(radius: BlastRadius) -> tuple[Term, ...]:
    """The condition that keeps to pods with ``optInLabel``."""
    if radius.opt_in_label is None:
        return ()
    key, is_pair, value = radius.opt_in_label.partition("=")
    return (Term(key, "In", (value,)) if is_pair else Term(key, "Exists"),)


@dataclass(frozen=True)
class Selection:
    """A selector written in the experiment file, if there was one, and further conditions."""

    written: str | None
    terms: tuple[Term, ...] = ()

    def __str__(self) -> str:
        return ",".join([*([self.written] if self.written else []), *map(str, self.terms)])


def read_workload(apps_v1: Any, workload: Workload, namespace: str, timeout: float) -> Any:
    """The Deployment or StatefulSet. Lets the API client's exceptions through."""
    read = (
        apps_v1.read_namespaced_deployment
        if workload.kind == "Deployment"
        else apps_v1.read_namespaced_stateful_set
    )
    return read(workload.name, namespace, _request_timeout=timeout)


def resolve(radius: BlastRadius, apps_v1: Any, timeout: float) -> Selection:
    """Turn the blast radius into a selector, reading the workload if it names one."""
    by_label = (*opt_in_terms(radius), *exclusion_terms(radius))
    workload = radius.workload_ref
    if workload is None:
        return Selection(radius.label_selector, by_label)
    if apps_v1 is None:
        raise EngineError(f"cannot read {workload.ref}: no client for the apps API")
    try:
        found = read_workload(apps_v1, workload, radius.namespace, timeout)
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            raise EngineError(
                f"{workload.ref} not found in namespace {radius.namespace!r}"
            ) from exc
        raise EngineError(
            f"reading {workload.ref} in {radius.namespace!r} failed: {describe_error(exc)}"
        ) from exc
    return Selection(None, (*selector_terms(found.spec.selector), *by_label))


def belongs_to(pod: Any, workload: Workload) -> bool:
    """Whether the workload manages the pod.

    A Deployment does so through a ReplicaSet, which it names after itself and a hash
    without dashes.
    """
    for owner in getattr(pod.metadata, "owner_references", None) or []:
        if owner.controller:
            if workload.kind == "Deployment":
                return bool(
                    owner.kind == "ReplicaSet" and owner.name.rpartition("-")[0] == workload.name
                )
            return bool(owner.kind == workload.kind and owner.name == workload.name)
    return False
