"""Shared steps for the kind tests that measure a Chaos Mesh fault while it is on."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import fault_measures
from .fault_measures import CONTEXT, NS


def chaos_objects(kind: str) -> list[dict[str, Any]]:
    from kubernetes import client, config

    config.load_kube_config(context=CONTEXT)  # type: ignore[no-untyped-call]
    listing: Any = client.CustomObjectsApi().list_namespaced_custom_object(
        "chaos-mesh.org", "v1alpha1", NS, kind.lower()
    )
    return list(listing["items"])


def injected(kind: str) -> bool:
    return any(
        c["type"] == "AllInjected" and c["status"] == "True"
        for item in chaos_objects(kind)
        for c in (item.get("status") or {}).get("conditions") or []
    )


def run_and_measure(
    experiment: Path, reports: Path, kind: str, measure: Callable[[], Any]
) -> tuple[dict[str, Any], Any]:
    """Run the experiment, calling ``measure`` once while the fault is on."""
    return fault_measures.run_and_measure(
        experiment, reports, "chaos-mesh", kind, lambda: injected(kind), measure
    )
