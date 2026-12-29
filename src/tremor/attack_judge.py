"""Reads which ARTEX detection rules noticed each attack step.

The judge does not decide anything about detection. It only pairs each step with the rule
that watches it, using the detections the caller collected from ARTEX. A rule that watches
no built-in step is listed separately, so it is never silently dropped.
"""

from __future__ import annotations

import copy
from typing import Any

#: The ARTEXXETRA Kubernetes rule that watches each step, from its audit rules.
#: Steps with no entry are not watched by any rule ARTEX has at the moment.
RULE_FOR_STEP: dict[str, str] = {
    "check-own-permissions": "kube-permission-check",
    "shell-in-pod": "kube-service-shell",
    "privileged-pod-dry-run": "kube-privileged",
    "cluster-admin-binding-dry-run": "kube-cluster-admin",
    "anonymous-read": "kube-anonymous",
}


def judge(record: dict[str, Any], detections: list[str]) -> dict[str, Any]:
    """Return a copy of ``record`` with ``noticedBy`` on each step and ``otherAlerts``."""
    fired = set(detections)
    watched = set(RULE_FOR_STEP.values())
    result = copy.deepcopy(record)
    for step in result["steps"]:
        rule = RULE_FOR_STEP.get(step["step"])
        step["noticedBy"] = [rule] if rule is not None and rule in fired else []
    result["otherAlerts"] = sorted(fired - watched)
    return result
