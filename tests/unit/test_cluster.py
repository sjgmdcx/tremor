"""A cluster's identity is the UID of its kube-system namespace, not its context name."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from kubernetes import client

from tremor import cluster, kube
from tremor.cluster import ClusterIdentity, ClusterIdentityError, read_cluster_uid

UID = "3f1c2a34-9b1d-4a53-8a70-0f6f3d1f6f10"


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    seen = SimpleNamespace(contexts=[], reads=[], uid=UID, error=None)

    class Core:
        def __init__(self, api_client: Any) -> None:
            pass

        def read_namespace(self, name: str, **kwargs: Any) -> Any:
            seen.reads.append((name, kwargs))
            if seen.error is not None:
                raise seen.error
            return SimpleNamespace(metadata=SimpleNamespace(uid=seen.uid))

    def api_client(context: str | None) -> object:
        seen.contexts.append(context)
        return object()

    monkeypatch.setattr(kube, "api_client", api_client)
    monkeypatch.setattr(client, "CoreV1Api", Core)
    return seen


def test_reads_the_kube_system_uid_of_the_given_context(api: SimpleNamespace) -> None:
    assert read_cluster_uid("prod-eu") == UID
    assert api.contexts == ["prod-eu"]
    ((name, kwargs),) = api.reads
    assert name == "kube-system"
    assert kwargs["_request_timeout"] == cluster.REQUEST_TIMEOUT_SECONDS


def test_a_forbidden_read_says_what_is_missing(api: SimpleNamespace) -> None:
    api.error = client.ApiException(status=403, reason="Forbidden")
    with pytest.raises(ClusterIdentityError, match="403 Forbidden") as caught:
        read_cluster_uid(None)
    assert "get on the kube-system namespace" in str(caught.value)
    assert "\n" not in str(caught.value)


def test_a_connection_failure_is_an_identity_error(api: SimpleNamespace) -> None:
    api.error = OSError("connection refused")
    with pytest.raises(ClusterIdentityError, match="connection refused"):
        read_cluster_uid(None)


def test_a_namespace_without_a_uid_is_an_identity_error(api: SimpleNamespace) -> None:
    api.uid = None
    with pytest.raises(ClusterIdentityError, match="no UID"):
        read_cluster_uid(None)


def test_identity_is_read_once_and_only_when_asked() -> None:
    calls: list[str | None] = []

    def reader(context: str | None) -> str:
        calls.append(context)
        return UID

    identity = ClusterIdentity("prod-eu", reader)
    assert calls == []
    assert identity.uid() == identity.uid() == UID
    assert calls == ["prod-eu"]


def test_a_failed_read_is_not_retried() -> None:
    calls: list[str | None] = []

    def reader(context: str | None) -> str:
        calls.append(context)
        raise ClusterIdentityError("unreachable")

    identity = ClusterIdentity(None, reader)
    for _ in range(2):
        with pytest.raises(ClusterIdentityError, match="unreachable"):
            identity.uid()
    assert calls == [None]
