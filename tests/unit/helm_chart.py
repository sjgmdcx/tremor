"""Render the Helm chart in deploy/helm/tremor and answer RBAC questions about it.

The chart tests need the helm binary. They are skipped where it is missing, unless
TREMOR_REQUIRE_HELM=1 is set, as in CI, where a missing binary is a failure.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "helm" / "tremor"
NAMESPACE = "tremor-system"
RELEASE = "tremor"
DIGEST = "sha256:" + "a" * 64
#: The oldest Kubernetes minor version CI tests the chart on.
KUBE_VERSION = "1.35.0"


def helm() -> str:
    found = shutil.which("helm")
    if found:
        return found
    if os.environ.get("TREMOR_REQUIRE_HELM") == "1":
        pytest.fail("helm is not installed and TREMOR_REQUIRE_HELM=1 is set")
    pytest.skip("helm is not installed")


def base_values() -> dict[str, Any]:
    """The smallest values a real install needs: an image pinned by digest."""
    return {"image": {"repository": "ghcr.io/example/tremor-runner", "digest": DIGEST}}


def _merge(into: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = dict(into)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def render_raw(
    values: dict[str, Any] | None, tmp_path: Path, *extra: str
) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(values or {}), encoding="utf-8")
    return subprocess.run(  # noqa: S603
        [
            helm(),
            "template",
            RELEASE,
            str(CHART),
            "--namespace",
            NAMESPACE,
            "--kube-version",
            KUBE_VERSION,
            "-f",
            str(path),
            *extra,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def render(
    tmp_path: Path, values: dict[str, Any] | None = None, *extra: str
) -> list[dict[str, Any]]:
    """Every object the chart renders with the base values plus ``values``."""
    result = render_raw(_merge(base_values(), values or {}), tmp_path, *extra)
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def of_kind(docs: Iterable[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [d for d in docs if d.get("kind") == kind]


def named(docs: Iterable[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    (doc,) = [d for d in of_kind(docs, kind) if d["metadata"]["name"] == name]
    return doc


@dataclass(frozen=True)
class Subject:
    namespace: str
    name: str


RUNNER = Subject(NAMESPACE, "tremor-runner")
JOB = Subject(NAMESPACE, "tremor-job")


class Rbac:
    """Answers "can this service account do this?" from the rendered RBAC objects only.

    Mirrors the RBAC authoriser for the cases the chart uses: Roles and ClusterRoles,
    bound by RoleBindings (namespace only) or ClusterRoleBindings (everywhere).
    """

    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self.docs = docs
        self.roles = {
            (d["metadata"]["namespace"], d["metadata"]["name"]): d for d in of_kind(docs, "Role")
        }
        self.cluster_roles = {d["metadata"]["name"]: d for d in of_kind(docs, "ClusterRole")}

    def _rules(self, binding: dict[str, Any]) -> list[dict[str, Any]]:
        ref = binding["roleRef"]
        if ref["kind"] == "ClusterRole":
            role = self.cluster_roles.get(ref["name"])
        else:
            role = self.roles.get((binding["metadata"]["namespace"], ref["name"]))
        assert role is not None, f"binding {binding['metadata']['name']} refers to a missing role"
        return list(role.get("rules") or [])

    @staticmethod
    def _binds(binding: dict[str, Any], who: Subject) -> bool:
        return any(
            s.get("kind") == "ServiceAccount"
            and s.get("name") == who.name
            and s.get("namespace") == who.namespace
            for s in binding.get("subjects") or []
        )

    def rules_for(self, who: Subject, namespace: str | None) -> list[dict[str, Any]]:
        """Rules that apply to ``who`` in ``namespace`` (None: cluster-scoped resources)."""
        rules: list[dict[str, Any]] = []
        for b in of_kind(self.docs, "ClusterRoleBinding"):
            if self._binds(b, who):
                rules += self._rules(b)
        if namespace is not None:
            for b in of_kind(self.docs, "RoleBinding"):
                if b["metadata"]["namespace"] == namespace and self._binds(b, who):
                    rules += self._rules(b)
        return rules

    def can(
        self,
        who: Subject,
        verb: str,
        resource: str,
        *,
        group: str = "",
        namespace: str | None = None,
        name: str | None = None,
    ) -> bool:
        """``name`` checks one object, against a rule's ``resourceNames``."""
        for rule in self.rules_for(who, namespace):
            only = rule.get("resourceNames")
            if name is not None and only and name not in only:
                continue
            if (
                group in rule.get("apiGroups", [])
                and resource in rule.get("resources", [])
                and verb in rule.get("verbs", [])
            ):
                return True
        return False

    def namespaces_with_bindings(self, who: Subject) -> set[str]:
        return {
            b["metadata"]["namespace"]
            for b in of_kind(self.docs, "RoleBinding")
            if self._binds(b, who)
        }

    def has_cluster_binding(self, who: Subject) -> bool:
        return any(self._binds(b, who) for b in of_kind(self.docs, "ClusterRoleBinding"))
