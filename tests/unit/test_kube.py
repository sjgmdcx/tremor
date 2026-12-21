"""In a pod Tremor authenticates with its service account, never a kubeconfig."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tremor import kube
from tremor.engines.base import EngineError


@pytest.fixture
def sa_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "sa"
    d.mkdir()
    (d / "token").write_text("t", encoding="utf-8")
    (d / "namespace").write_text("tremor-system\n", encoding="utf-8")
    monkeypatch.setattr(kube, "SERVICE_ACCOUNT_DIR", d)
    return d


class _Calls:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def incluster(self) -> None:
        self.calls.append(("incluster", None))

    def kubeconfig(self, context: str | None = None) -> None:
        self.calls.append(("kubeconfig", context))


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    from kubernetes import config

    c = _Calls()
    monkeypatch.setattr(config, "load_incluster_config", c.incluster)
    monkeypatch.setattr(config, "load_kube_config", c.kubeconfig)
    return c


def test_in_pod_needs_both_the_env_and_the_token(
    sa_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    assert kube.in_pod()
    (sa_dir / "token").unlink()
    assert not kube.in_pod()
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST")
    assert not kube.in_pod()


def test_in_pod_without_context_uses_the_service_account(
    sa_dir: Path, monkeypatch: pytest.MonkeyPatch, calls: _Calls
) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    monkeypatch.setenv("KUBECONFIG", "/somewhere/kubeconfig")  # ignored in a pod
    kube.load_config(None)
    assert calls.calls == [("incluster", None)]
    assert kube.resolve_context(None) == kube.IN_CLUSTER


def test_in_cluster_name_uses_the_service_account(
    sa_dir: Path, monkeypatch: pytest.MonkeyPatch, calls: _Calls
) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    kube.load_config(kube.IN_CLUSTER)
    assert calls.calls == [("incluster", None)]


def test_in_cluster_name_outside_a_pod_is_an_error(
    monkeypatch: pytest.MonkeyPatch, calls: _Calls
) -> None:
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    with pytest.raises(EngineError, match="not running in a pod"):
        kube.load_config(kube.IN_CLUSTER)
    assert calls.calls == []


def test_named_context_uses_the_kubeconfig_even_in_a_pod(
    sa_dir: Path, monkeypatch: pytest.MonkeyPatch, calls: _Calls
) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    kube.load_config("kind-tremor")
    assert calls.calls == [("kubeconfig", "kind-tremor")]
    assert kube.resolve_context("kind-tremor") == "kind-tremor"


def test_outside_a_pod_uses_the_kubeconfig(
    monkeypatch: pytest.MonkeyPatch, calls: _Calls
) -> None:
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    kube.load_config(None)
    assert calls.calls == [("kubeconfig", None)]


def test_load_errors_become_engine_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from kubernetes import config

    def boom(context: str | None = None) -> None:
        raise RuntimeError("no kubeconfig")

    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    monkeypatch.setattr(config, "load_kube_config", boom)
    with pytest.raises(EngineError, match="no kubeconfig"):
        kube.load_config("x")


def test_pod_namespace(sa_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    assert kube.pod_namespace() == "tremor-system"
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST")
    assert kube.pod_namespace() is None


def test_every_engine_loads_config_through_kube() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "tremor"
    offenders = [
        str(p.relative_to(root))
        for p in root.rglob("*.py")
        if p.name != "kube.py"
        and any(
            name in p.read_text(encoding="utf-8")
            for name in ("load_kube_config", "new_client_from_config", "load_incluster_config")
        )
    ]
    assert offenders == []
