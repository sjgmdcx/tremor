"""Which cluster this is, whatever its kubeconfig context is called.

A context name is a label in a local file: anyone can rename it, or point it at
another cluster. The UID of the ``kube-system`` namespace is set when the cluster is
created and does not change, so Tremor uses it as the cluster's identity, in run
records and in ``allowedContexts``. A cluster restored from another's etcd snapshot
keeps the original's UID, so the two cannot be told apart this way.
"""

from __future__ import annotations

from collections.abc import Callable

IDENTITY_NAMESPACE = "kube-system"
REQUEST_TIMEOUT_SECONDS = 10


class ClusterIdentityError(Exception):
    """The cluster's identity could not be read."""


def read_cluster_uid(context: str | None) -> str:
    """The UID of ``kube-system`` in the cluster ``context`` reaches."""
    from kubernetes import client

    from tremor import kube

    try:
        api = client.CoreV1Api(kube.api_client(context))
        found = api.read_namespace(IDENTITY_NAMESPACE, _request_timeout=REQUEST_TIMEOUT_SECONDS)
    except client.ApiException as exc:
        hint = (
            f"; the account needs get on the {IDENTITY_NAMESPACE} namespace"
            if exc.status == 403
            else ""
        )
        raise ClusterIdentityError(
            f"cannot read the cluster's identity: {exc.status} {exc.reason}{hint}"
        ) from exc
    except Exception as exc:
        raise ClusterIdentityError(f"cannot read the cluster's identity: {exc}") from exc
    uid = found.metadata.uid if found.metadata is not None else None
    if not uid:
        raise ClusterIdentityError(f"the {IDENTITY_NAMESPACE} namespace has no UID")
    return str(uid)


class ClusterIdentity:
    """The identity of one run's cluster: read when first asked for, and only once."""

    def __init__(
        self, context: str | None, reader: Callable[[str | None], str] = read_cluster_uid
    ) -> None:
        self._context = context
        self._reader = reader
        self._uid: str | None = None
        self._error: str | None = None

    def uid(self) -> str:
        """Raises :class:`ClusterIdentityError` if it cannot be read."""
        if self._error is not None:
            raise ClusterIdentityError(self._error)
        if self._uid is None:
            try:
                self._uid = self._reader(self._context)
            except ClusterIdentityError as exc:
                self._error = str(exc)
                raise
        return self._uid
