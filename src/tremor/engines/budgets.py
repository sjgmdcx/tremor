"""Refuse a run that would take down more pods than a PodDisruptionBudget allows.

Kubernetes enforces these budgets for evictions only. Deleting a pod, killing its
container or scaling its workload down goes straight past them, so Tremor checks first.

The check assumes the worst: the fault hits as many of a budget's pods as it can. Targets
are picked at random, by Chaos Mesh in some cases, and an answer that depended on the pick
could differ between the dry run and the run.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tremor.engines.base import EngineError, describe_error
from tremor.targeting import selector_terms

#: How long a budget's controller gets to catch up with pods that have just come back.
LAG_SECONDS = 5.0
_POLL_SECONDS = 1.0


def check_budgets(
    policy_v1: Any,
    namespace: str,
    pods: list[Any],
    down: int,
    *,
    timeout: float,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict[str, int]:
    """Check a fault that takes down ``down`` of ``pods``. Changes nothing.

    Returns how many disruptions each budget on those pods allows. Raises
    :class:`EngineError` if one allows too few, or if that cannot be found out.
    """
    if down < 1:
        return {}
    if policy_v1 is None:
        raise EngineError("cannot check PodDisruptionBudgets: no client for the policy API")
    start = clock()
    while True:
        try:
            budgets = policy_v1.list_namespaced_pod_disruption_budget(
                namespace, _request_timeout=timeout
            ).items
        except Exception as exc:
            raise EngineError(
                f"listing PodDisruptionBudgets in {namespace!r} failed, so nothing was done: "
                f"{describe_error(exc)}"
            ) from exc
        allowed, problem = _judge(budgets, pods, down)
        if problem is None:
            return allowed
        if clock() - start >= LAG_SECONDS:
            raise EngineError(problem)
        sleep(_POLL_SECONDS)


def _judge(budgets: list[Any], pods: list[Any], down: int) -> tuple[dict[str, int], str | None]:
    allowed: dict[str, int] = {}
    for budget in budgets:
        if budget.spec.selector is None:  # matches no pod, unlike an empty one
            continue
        terms = selector_terms(budget.spec.selector)
        covered = sum(all(t.matches(p.metadata.labels or {}) for t in terms) for p in pods)
        if not covered:
            continue
        name, status = budget.metadata.name, budget.status
        # Kubernetes defines disruptionsAllowed only for the generation it was worked out for.
        if status is None or status.observed_generation != budget.metadata.generation:
            return {}, (
                f"the status of PodDisruptionBudget {name!r} is out of date, so what it allows "
                "is not known; nothing was done"
            )
        worst = min(down, covered)
        if worst > status.disruptions_allowed:
            return {}, (
                f"the fault could take down {worst} pod{'' if worst == 1 else 's'} of "
                f"PodDisruptionBudget {name!r}, which now allows {status.disruptions_allowed}; "
                "nothing was done. To break the budget on purpose, set "
                "blastRadius.podDisruptionBudgets: ignore"
            )
        allowed[name] = status.disruptions_allowed
    return allowed, None
