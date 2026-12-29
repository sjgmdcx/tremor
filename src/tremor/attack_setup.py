"""Setup for attack-step runs: the egress policy, the three identities and the network log.

Order matters. The deny-all egress policy is applied before any probe pod exists, and
the probe is only trusted once the policy is confirmed enforced by the network plugin.

Three identities are kept apart so that none can act as another:

* runner: creates the namespace, the policy and the decoy accounts. It is never a decoy.
* probe: no API token mounted and no rights, so it cannot escalate.
* decoy: the attack identity, with rights only inside the decoy namespace.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

#: The names the three identities take in a decoy namespace.
RUNNER_SA = "tremor-runner"
PROBE_SA = "tremor-probe"
DECOY_SA = "tremor-decoy"


def deny_all_egress_policy(namespace: str) -> dict[str, Any]:
    """A NetworkPolicy that selects every pod in ``namespace`` and allows no egress."""
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {"name": "tremor-deny-all-egress", "namespace": namespace},
        "spec": {"podSelector": {}, "policyTypes": ["Egress"], "egress": []},
    }


def _service_account(name: str, namespace: str, *, automount: bool) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": name, "namespace": namespace},
        "automountServiceAccountToken": automount,
    }


def decoy_identities(namespace: str) -> dict[str, dict[str, Any]]:
    """The three identities, each as the objects to create for it."""
    decoy_role = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "Role",
        "metadata": {"name": "tremor-decoy", "namespace": namespace},
        "rules": [
            {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list"]},
            # Lets the decoy attempt a binding to cluster-admin, as a dry run only. Without
            # bind, the API server refuses it before it is recorded, so no alert would fire.
            {
                "apiGroups": ["rbac.authorization.k8s.io"],
                "resources": ["rolebindings"],
                "verbs": ["create"],
            },
            {
                "apiGroups": ["rbac.authorization.k8s.io"],
                "resources": ["clusterroles"],
                "resourceNames": ["cluster-admin"],
                "verbs": ["bind"],
            },
        ],
    }
    decoy_binding = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": "tremor-decoy", "namespace": namespace},
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "Role",
            "name": "tremor-decoy",
        },
        "subjects": [{"kind": "ServiceAccount", "name": DECOY_SA, "namespace": namespace}],
    }
    return {
        "runner": {
            "serviceAccount": _service_account(RUNNER_SA, namespace, automount=True),
            "roles": [],
            "roleBindings": [],
        },
        "probe": {
            "serviceAccount": _service_account(PROBE_SA, namespace, automount=False),
            "roles": [],
            "roleBindings": [],
        },
        "decoy": {
            "serviceAccount": _service_account(DECOY_SA, namespace, automount=True),
            "roles": [decoy_role],
            "roleBindings": [decoy_binding],
        },
    }


class NetworkLog:
    """Appends one JSON line per network attempt. It holds addresses and results only."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, *, source: str, destination: str, port: int, result: str) -> None:
        line = {
            "time": datetime.now(timezone.utc).isoformat(),
            "source": source,
            "destination": destination,
            "port": port,
            "result": result,
        }
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, sort_keys=True) + "\n")


def setup_plan(namespace: str) -> list[dict[str, Any]]:
    """Every object to create for a run, in the order they must be applied.

    The deny-all policy comes first, so nothing else in the namespace has a route out
    before the policy exists.
    """
    ids = decoy_identities(namespace)
    plan: list[dict[str, Any]] = [deny_all_egress_policy(namespace)]
    for key in ("runner", "probe", "decoy"):
        plan.append(ids[key]["serviceAccount"])
        plan.extend(ids[key]["roles"])
        plan.extend(ids[key]["roleBindings"])
    return plan


def probe_pod(namespace: str) -> dict[str, Any]:
    """The pod that probes from inside the decoy namespace. Unprivileged, with no token."""
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "tremor-probe", "namespace": namespace},
        "spec": {
            "serviceAccountName": PROBE_SA,
            "automountServiceAccountToken": False,
            "hostNetwork": False,
            "hostPID": False,
            "hostIPC": False,
            "restartPolicy": "Never",
            "containers": [
                {
                    "name": "probe",
                    "image": "registry.k8s.io/pause:3.10",
                    "securityContext": {
                        "privileged": False,
                        "allowPrivilegeEscalation": False,
                        "runAsNonRoot": True,
                        "capabilities": {"drop": ["ALL"]},
                    },
                }
            ],
        },
    }
