"""Shared steps for the kind tests that measure a Chaos Mesh fault while it is on."""

from __future__ import annotations

import json
import subprocess
import threading
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tremor import cli

CONTEXT = "kind-tremor"
NS = "tremor-demo"
DEMO = "http://127.0.0.1:30080/"
FRAGILE = "http://127.0.0.1:30081/"


def kubectl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    out = subprocess.run(  # noqa: S603
        ["kubectl", "--context", CONTEXT, "-n", NS, *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert not check or out.returncode == 0, out.stderr
    return out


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


def seconds(url: str) -> float:
    started = time.monotonic()
    with urllib.request.urlopen(url, timeout=20) as response:  # noqa: S310
        response.read()
    return time.monotonic() - started


def run_and_measure(
    experiment: Path, reports: Path, kind: str, measure: Callable[[], Any]
) -> tuple[dict[str, Any], Any]:
    """Run the experiment, calling ``measure`` once while the fault is on."""
    measured: list[Any] = []

    def watch() -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if injected(kind):
                measured.append(measure())
                return
            time.sleep(0.5)

    watcher = threading.Thread(target=watch)
    watcher.start()
    argv = ["run", str(experiment), "--engine", "chaos-mesh", "--context", CONTEXT, "--yes"]
    code = cli.main([*argv, "--report-dir", str(reports)])
    watcher.join()

    (path,) = reports.rglob("report.json")
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    assert data["status"] == "completed", data.get("abortReason") or data.get("error")
    assert data["verdict"] == "held", data["probeResults"]
    assert code == 0
    assert data["injection"]["details"]["chaosKind"] == kind
    assert data["restore"]["ok"] is True
    assert measured, "the fault was never seen injected"
    return data, measured[0]
