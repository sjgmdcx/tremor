"""How Tremor reaches the Kubernetes API.

In a pod Tremor authenticates with its service account and never reads a
kubeconfig, so the runner and its Jobs need nothing mounted but their projected
token. Outside a pod, or when ``--context`` names a context, it uses the
kubeconfig as before.

The service account's cluster is called :data:`IN_CLUSTER` wherever Tremor needs
a context name: in run records, and in the tool config's ``allowedContexts``,
which must list ``in-cluster`` before node or control-plane faults may run from a
pod.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from tremor.engines.base import EngineError

#: The context name Tremor uses for the cluster its own pod runs in.
IN_CLUSTER = "in-cluster"
SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def in_pod() -> bool:
    """True when running in a Kubernetes pod with a service account token."""
    return (
        bool(os.environ.get("KUBERNETES_SERVICE_HOST"))
        and (SERVICE_ACCOUNT_DIR / "token").is_file()
    )


def pod_namespace() -> str | None:
    """The namespace of the pod Tremor runs in, or None outside a pod."""
    if not in_pod():
        return None
    try:
        return (SERVICE_ACCOUNT_DIR / "namespace").read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _use_service_account(context: str | None) -> bool:
    if context == IN_CLUSTER:
        if not in_pod():
            raise EngineError(
                f"context {IN_CLUSTER!r} means the pod's service account, but Tremor is not "
                "running in a pod"
            )
        return True
    return context is None and in_pod()


def load_config(context: str | None) -> None:
    """Configure the default client: the service account in a pod, else the kubeconfig."""
    from kubernetes import config

    if _use_service_account(context):
        try:
            config.load_incluster_config()  # type: ignore[no-untyped-call]
        except Exception as exc:
            raise EngineError(f"cannot use the pod's service account: {exc}") from exc
        return
    try:
        config.load_kube_config(context=context)  # type: ignore[no-untyped-call]
    except Exception as exc:
        raise EngineError(f"cannot load kubeconfig (context={context!r}): {exc}") from exc


def api_client(context: str | None) -> Any:
    """A new API client, configured as :func:`load_config` would."""
    from kubernetes import client

    load_config(context)
    return client.ApiClient()


def kubeconfig_current_context() -> str | None:
    """The kubeconfig's current context name, or None if it cannot be read."""
    try:
        from kubernetes import config

        _, active = config.list_kube_config_contexts()  # type: ignore[no-untyped-call]
    except Exception:
        return None
    name = active.get("name") if isinstance(active, dict) else None
    return str(name) if name else None


def resolve_context(context: str | None) -> str | None:
    """The context a run will use, by name: the one given, ``in-cluster`` in a pod,
    else the kubeconfig's current context."""
    if context:
        return context
    if in_pod():
        return IN_CLUSTER
    return kubeconfig_current_context()
