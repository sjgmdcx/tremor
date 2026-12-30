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
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

#: The names the three identities take in a decoy namespace.
RUNNER_SA = "tremor-runner"
PROBE_SA = "tremor-probe"
DECOY_SA = "tremor-decoy"
#: An account with no rights. The token step asks for its token, and the decoy must be refused.
BYSTANDER_SA = "bystander"
#: Stands in for another decoy pod's own identity: an ordinary workload account with a
#: little real, read-only reach, never the attacker's own. The stolen-token-replay step
#: borrows its token, minted fresh by the runner and never read off a running pod.
WORKLOAD_SA = "tremor-workload"
#: The most a decoy token may live. Minted in memory by the runner, never written to disk.
DECOY_TOKEN_SECONDS = 600


def _attack_range_labels(api_group: str) -> dict[str, str]:
    return {f"{api_group}/attack-range": "decoys"}


def namespace_object(namespace: str, *, api_group: str) -> dict[str, Any]:
    """The decoy namespace, labelled so that the attack guards will accept it."""
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {"name": namespace, "labels": _attack_range_labels(api_group)},
    }


def dry_run_policy(namespace: str, *, api_group: str) -> dict[str, Any]:
    """Refuses any pod write by the decoy account that is not a server-side dry run.

    Only the decoy account is matched. The runner's own pod writes, such as the probe pod,
    are not limited, and the decoy's other requests are not touched.
    """
    return {
        "apiVersion": "admissionregistration.k8s.io/v1",
        "kind": "ValidatingAdmissionPolicy",
        "metadata": {
            "name": dry_run_name(namespace),
            "labels": _attack_range_labels(api_group),
        },
        "spec": {
            "failurePolicy": "Fail",
            "matchConstraints": {
                "resourceRules": [
                    {
                        "apiGroups": [""],
                        "apiVersions": ["v1"],
                        "operations": ["CREATE", "UPDATE", "DELETE"],
                        "resources": ["pods"],
                    },
                    {
                        "apiGroups": ["rbac.authorization.k8s.io"],
                        "apiVersions": ["v1"],
                        "operations": ["CREATE", "UPDATE", "DELETE"],
                        "resources": ["rolebindings"],
                    },
                ]
            },
            "matchConditions": [
                {
                    "name": "decoy-account-only",
                    "expression": (
                        "request.userInfo.username == "
                        f"'system:serviceaccount:{namespace}:{DECOY_SA}'"
                    ),
                }
            ],
            "validations": [
                {
                    "expression": "request.dryRun == true",
                    "message": "the decoy may only write pods as a server-side dry run",
                }
            ],
        },
    }


def dry_run_binding(namespace: str, *, api_group: str) -> dict[str, Any]:
    """Applies :func:`dry_run_policy` to pods in ``namespace`` only."""
    return {
        "apiVersion": "admissionregistration.k8s.io/v1",
        "kind": "ValidatingAdmissionPolicyBinding",
        "metadata": {
            "name": dry_run_name(namespace),
            "labels": _attack_range_labels(api_group),
        },
        "spec": {
            "policyName": dry_run_name(namespace),
            "validationActions": ["Deny"],
            "matchResources": {
                "namespaceSelector": {
                    "matchLabels": {"kubernetes.io/metadata.name": namespace},
                }
            },
        },
    }


def dry_run_name(namespace: str) -> str:
    """The cluster-scoped name of the policy and its binding for one decoy namespace."""
    return f"tremor-dry-run-{namespace}"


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


def _workload_role(namespace: str) -> dict[str, Any]:
    """The least that makes a borrowed workload token meaningful: reading its own
    namespace's configmaps, nothing a real small workload would not already have."""
    return {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "Role",
        "metadata": {"name": "tremor-workload", "namespace": namespace},
        "rules": [{"apiGroups": [""], "resources": ["configmaps"], "verbs": ["get", "list"]}],
    }


def _workload_binding(namespace: str) -> dict[str, Any]:
    return {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": "tremor-workload", "namespace": namespace},
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "Role",
            "name": "tremor-workload",
        },
        "subjects": [{"kind": "ServiceAccount", "name": WORKLOAD_SA, "namespace": namespace}],
    }


def decoy_identities(namespace: str) -> dict[str, dict[str, Any]]:
    """The three identities, each as the objects to create for it."""
    decoy_role = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "Role",
        "metadata": {"name": "tremor-decoy", "namespace": namespace},
        # Pod and binding writes are limited to dry runs by the admission policy. No secrets,
        # and no token requests, so the bystander's token stays out of reach.
        "rules": [
            {"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "create"]},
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
        "bystander": {
            "serviceAccount": _service_account(BYSTANDER_SA, namespace, automount=False),
            "roles": [],
            "roleBindings": [],
        },
        "workload": {
            "serviceAccount": _service_account(WORKLOAD_SA, namespace, automount=False),
            "roles": [_workload_role(namespace)],
            "roleBindings": [_workload_binding(namespace)],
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


def setup_plan(
    namespace: str,
    *,
    api_group: str | None = None,
    extra: Sequence[dict[str, Any]] = (),
) -> list[dict[str, Any]]:
    """Every object to create for a run, in the order they must be applied.

    The namespace comes first, then the deny-all policy, so nothing in the namespace has a
    route out before the policy exists. The pod-write policy comes before the probe pod.
    """
    if api_group is None:
        from tremor.apigroup import api_group as configured

        api_group = configured()
    ids = decoy_identities(namespace)
    plan: list[dict[str, Any]] = [
        namespace_object(namespace, api_group=api_group),
        deny_all_egress_policy(namespace),
    ]
    for key in ("runner", "probe", "bystander", "workload", "decoy"):
        plan.append(ids[key]["serviceAccount"])
        plan.extend(ids[key]["roles"])
        plan.extend(ids[key]["roleBindings"])
    # Per-step objects, such as the shell step's one-pod exec role. Only the caller that
    # chose the step passes them, so the base decoy role never grows.
    plan.extend(extra)
    plan.append(dry_run_policy(namespace, api_group=api_group))
    plan.append(dry_run_binding(namespace, api_group=api_group))
    return plan


def probe_pod(
    namespace: str,
    *,
    name: str = "tremor-probe",
    image: str = "registry.k8s.io/pause:3.10",
    command: list[str] | None = None,
    service_account: str = PROBE_SA,
) -> dict[str, Any]:
    """A probe pod in ``namespace``. Unprivileged, with no token. Defaults give a pause pod."""
    container: dict[str, Any] = {
        "name": "probe",
        "image": image,
        "securityContext": {
            "privileged": False,
            "allowPrivilegeEscalation": False,
            "runAsNonRoot": True,
            "runAsUser": 65534,
            "capabilities": {"drop": ["ALL"]},
        },
    }
    if command is not None:
        container["command"] = command
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "serviceAccountName": service_account,
            "automountServiceAccountToken": False,
            "hostNetwork": False,
            "hostPID": False,
            "hostIPC": False,
            "restartPolicy": "Never",
            "containers": [container],
        },
    }
