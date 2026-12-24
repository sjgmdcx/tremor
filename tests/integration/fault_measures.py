"""Measures what a fault does to the kind demo apps, whichever engine injected it.

A run that only reports success would not show that anything happened.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from tremor import cli
from tremor.resources import to_flat

CONTEXT = "kind-tremor"
NS = "tremor-demo"
DEMO = "http://127.0.0.1:30080/"
FRAGILE = "http://127.0.0.1:30081/"
EXAMPLES = Path(__file__).parents[2] / "examples" / "kind"
MIB = 1024 * 1024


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


def seconds(url: str) -> float:
    started = time.monotonic()
    with urllib.request.urlopen(url, timeout=20) as response:  # noqa: S310
        response.read()
    return time.monotonic() - started


def demo_calls_fragile() -> tuple[bool, float]:
    """Whether a demo pod gets an answer from the fragile Service, and how long it took."""
    started = time.monotonic()
    call = ["wget", "-q", "-T", "4", "-O", "/dev/null", "http://fragile/"]
    out = kubectl("exec", "deploy/demo", "--", *call, check=False)
    return out.returncode == 0, time.monotonic() - started


def cgroup(name: str) -> str:
    """A file of the fragile app's own container cgroup."""
    return kubectl("exec", "deploy/fragile", "--", "cat", f"/sys/fs/cgroup/{name}").stdout


def cores_used(over: float = 5) -> float:
    def usage() -> tuple[float, float]:
        stat = dict(line.split() for line in cgroup("cpu.stat").splitlines())
        return time.monotonic(), int(stat["usage_usec"]) / 1e6

    (t0, used0) = usage()
    time.sleep(over)
    (t1, used1) = usage()
    return (used1 - used0) / (t1 - t0)


def memory() -> int:
    return int(cgroup("memory.current"))


def web_containers(app: str) -> dict[str, dict[str, Any]]:
    """Status of the web container, by pod name."""
    pods = json.loads(kubectl("get", "pods", "-l", f"app={app}", "-o", "json").stdout)["items"]
    return {p["metadata"]["name"]: p["status"]["containerStatuses"][0] for p in pods}


def all_ready() -> bool:
    return all(c["ready"] for app in ("demo", "fragile") for c in web_containers(app).values())


def peak_memory() -> int:
    peak = 0
    for _ in range(10):
        peak = max(peak, memory())
        time.sleep(1)
    return peak


def variant(tmp_path: Path, example: Path, **changes: Any) -> Path:
    data = to_flat(yaml.safe_load(example.read_text("utf-8")))
    for key, value in changes.items():
        data[key] = {**data[key], **value} if isinstance(value, dict) else value
    path = tmp_path / "variant.tremor.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def peer_latency(tmp_path: Path, duration: str) -> Path:
    """One second of latency between the demo and fragile apps only."""
    data = to_flat(
        yaml.safe_load((EXAMPLES / "network" / "partition.tremor.yaml").read_text("utf-8"))
    )
    data["fault"] = {**data["fault"], "type": "network-latency", "latency": "1s"}
    data["duration"] = duration
    path = tmp_path / "peer-latency.tremor.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def run_and_measure(
    experiment: Path,
    reports: Path,
    engine: str,
    kind: str,
    injected: Callable[[], bool],
    measure: Callable[[], Any],
) -> tuple[dict[str, Any], Any]:
    """Run the experiment, calling ``measure`` once while the fault is on."""
    measured: list[Any] = []
    over = threading.Event()

    def watch() -> None:
        while not over.is_set():
            if injected():
                measured.append(measure())
                return
            time.sleep(0.5)

    watcher = threading.Thread(target=watch)
    watcher.start()
    argv = ["run", str(experiment), "--engine", engine, "--context", CONTEXT, "--yes"]
    code = cli.main([*argv, "--report-dir", str(reports)])
    over.set()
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
