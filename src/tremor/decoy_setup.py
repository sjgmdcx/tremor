"""The decoy range: create it, attack inside it, and take it away again.

``tremor run`` for an attack step builds the whole range from
:func:`tremor.attack_setup.setup_plan`, records how to undo it in the fault ledger
before anything is created, and removes it when the run ends. Each object is applied in
plan order, and the run stops at the first failure.

The decoy's token is requested for ten minutes and held in memory only. It is never written
to a file, a report or the ledger.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from kubernetes.client.exceptions import ApiException

from tremor.attack_setup import DECOY_SA, DECOY_TOKEN_SECONDS, dry_run_name
from tremor.engines.base import UndoAction
from tremor.ledger import UndoResult

#: The undo kind ``tremor recover`` uses to take a decoy range away.
DECOY_UNDO_KIND = "delete-decoy-range"


def apply_setup(plan: list[dict[str, Any]], apply: Callable[[dict[str, Any]], None]) -> int:
    """Apply each object in order. Returns how many were applied. Stops at a failure."""
    done = 0
    for obj in plan:
        apply(obj)
        done += 1
    return done


def decoy_undo_action(namespace: str) -> UndoAction:
    """The undo step to record before the range is created."""
    policy = dry_run_name(namespace)
    return UndoAction(
        kind=DECOY_UNDO_KIND,
        label=f"decoy namespace {namespace}",
        manual=(
            f"kubectl delete validatingadmissionpolicybinding {policy} && "
            f"kubectl delete validatingadmissionpolicy {policy} && "
            f"kubectl delete namespace {namespace}"
        ),
        params={"namespace": namespace, "policy": policy, "binding": policy},
    )


def delete_decoy_range_undoer(
    admission: Any, core: Any
) -> Callable[[UndoAction], tuple[UndoResult, str]]:
    """Remove the binding, the policy and the namespace, in that order. Safe to repeat.

    Something already gone counts as done. Any other failure is reported, and the rest of the
    steps are not tried, so nothing is left behind by a silent skip.
    """

    def undo(action: UndoAction) -> tuple[UndoResult, str]:
        p = action.params
        steps: list[tuple[str, Callable[[], Any]]] = [
            (
                f"admission binding {p['binding']}",
                lambda: admission.delete_validating_admission_policy_binding(p["binding"]),
            ),
            (
                f"admission policy {p['policy']}",
                lambda: admission.delete_validating_admission_policy(p["policy"]),
            ),
            (f"namespace {p['namespace']}", lambda: core.delete_namespace(p["namespace"])),
        ]
        deleted = 0
        for what, delete in steps:
            try:
                delete()
                deleted += 1
            except ApiException as exc:
                if exc.status == 404:
                    continue
                return "failed", f"could not delete {what}: {exc.reason}"
        if deleted == 0:
            return "already-undone", "the decoy range is already gone"
        return "undone", f"deleted namespace {p['namespace']} and its admission policy"

    return undo


def mint_token(
    core: Any,
    namespace: str,
    account: str,
    *,
    seconds: int = DECOY_TOKEN_SECONDS,
    bound_pod_name: str | None = None,
    bound_pod_uid: str | None = None,
) -> str:
    """A short-lived token for ``account``. Returned to the caller and nowhere else.

    Used for the decoy's own token, and, for the stolen-token-replay step with
    ``bound_pod_name``/``bound_pod_uid`` set, for the token minted for the throwaway
    workload pod that step creates. The API server binds such a token to that pod
    (``boundObjectRef``), so even a call sent from elsewhere carries the pod's name and UID
    in its own audit log, confirmed against a bare kube-apiserver 1.32 with
    ``RequestResponse`` auditing. The runner always mints this itself rather than reading a
    token off a running pod, so no real token is ever read, written to a file, a log or the
    report.
    """
    from kubernetes.client import (
        AuthenticationV1TokenRequest,
        V1BoundObjectReference,
        V1TokenRequestSpec,
    )

    bound_object_ref = None
    if bound_pod_name is not None:
        bound_object_ref = V1BoundObjectReference(
            kind="Pod", api_version="v1", name=bound_pod_name, uid=bound_pod_uid
        )
    body = AuthenticationV1TokenRequest(
        spec=V1TokenRequestSpec(expiration_seconds=seconds, bound_object_ref=bound_object_ref)
    )
    response = core.create_namespaced_service_account_token(
        name=account, namespace=namespace, body=body
    )
    return str(response.status.token)


def mint_decoy_token(core: Any, namespace: str) -> str:
    """A ten minute token for the decoy account. Returned to the caller and nowhere else."""
    return mint_token(core, namespace, DECOY_SA)
