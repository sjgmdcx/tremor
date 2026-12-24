"""TCP faults through a real Toxiproxy on kind: ``make e2e-toxiproxy``.

Each test measures connections to the shop while the fault is on. TREMOR_RUNNER_IMAGE names
the image of the Job that clears a toxic if Tremor dies; it must be loaded into kind.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.ledger import DEFAULT_NAMESPACE
from tremor.resources import to_flat

from . import ledger_helpers as lh

pytestmark = [
    pytest.mark.toxiproxy,
    pytest.mark.skipif(
        os.environ.get("TREMOR_TOXIPROXY") != "1", reason="TREMOR_TOXIPROXY=1 not set"
    ),
]

CONTEXT = "kind-tremor"
NS = "tremor-tcp"
SHOP = "http://127.0.0.1:30084/"
EXAMPLES = Path(__file__).parents[2] / "examples" / "kind" / "toxiproxy"


def kubectl(*args: str, stdin: str | None = None) -> str:
    out = subprocess.run(  # noqa: S603
        ["kubectl", "--context", CONTEXT, *args],  # noqa: S607
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


def pods() -> list[str]:
    out = kubectl("-n", NS, "get", "pods", "-l", "app=toxiproxy", "-o", "name")
    return [name.removeprefix("pod/") for name in out.split()]


def _path(pod: str) -> str:
    return f"/api/v1/namespaces/{NS}/pods/{pod}:8474/proxy/proxies/shop/toxics"


def toxics() -> list[list[str]]:
    """The names of the toxics in each Toxiproxy pod."""
    return [[t["name"] for t in json.loads(kubectl("get", "--raw", _path(p)))] for p in pods()]


def timers() -> list[str]:
    label = "app.kubernetes.io/component=toxic-timer"
    return kubectl("-n", DEFAULT_NAMESPACE, "get", "jobs", "-l", label, "-o", "name").split()


def get() -> tuple[int, float]:
    """Status, 0 for a broken connection, and seconds taken. Each call is a new connection."""
    started = time.monotonic()
    try:
        with urllib.request.urlopen(SHOP, timeout=10) as response:
            response.read()
            status = response.status
    except OSError:
        status = 0
    return status, time.monotonic() - started


def quick() -> bool:
    status, taken = get()
    return status == 200 and taken < 0.3


def slow() -> bool:
    return get()[1] > 0.45


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    lh.assert_clean(CONTEXT)
    lh.wait(lambda: all(quick() for _ in range(5)), 120, "the shop to answer through Toxiproxy")
    yield
    assert toxics() == [[], []]
    assert timers() == []


def _variant(tmp_path: Path, example: str, **changes: Any) -> Path:
    data = to_flat(yaml.safe_load((EXAMPLES / example).read_text("utf-8")))
    data.update(changes)
    path = tmp_path / "variant.tremor.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _fault(kind: str, **fields: Any) -> dict[str, Any]:
    proxy = {"service": "toxiproxy", "name": "shop"}
    return {"type": kind, "engine": "toxiproxy", "percent": 100, "proxy": proxy, **fields}


def _run(
    experiment: Path, reports: Path, *extra: str, measure: Callable[[], Any] = lambda: None
) -> tuple[int, dict[str, Any], Any]:
    """Run the experiment, calling ``measure`` once every pod has the toxic."""
    measured: list[Any] = []

    def watch() -> None:
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            if all(toxics()):
                measured.append(measure())
                return
            time.sleep(0.5)

    watcher = threading.Thread(target=watch)
    watcher.start()
    argv = ["run", str(experiment), "--context", CONTEXT, "--yes", "--report-dir", str(reports)]
    code = cli.main([*argv, *extra])
    watcher.join()
    (path,) = reports.rglob("report.json")
    report = json.loads(path.read_text(encoding="utf-8"))
    assert measured, f"the toxics were never seen: {report['error']}"
    return code, report, measured[0]


def test_latency_slows_every_connection_through_every_pod(tmp_path: Path) -> None:
    code, report, taken = _run(
        EXAMPLES / "latency.tremor.yaml",
        tmp_path,
        measure=lambda: [get()[1] for _ in range(10)],
    )
    assert code == 0
    assert report["verdict"] == "held", report["probeResults"]
    assert report["injection"]["engine"] == "toxiproxy"
    assert report["injection"]["targets"] == ["toxiproxy/shop"]
    assert sorted(report["injection"]["details"]["pods"]) == sorted(pods())
    assert report["restore"]["ok"] is True
    assert min(taken) > 0.49, taken
    lh.wait(quick, 10, "connections to be quick again")


def test_a_reset_breaks_a_share_of_connections(tmp_path: Path) -> None:
    code, report, seen = _run(
        EXAMPLES / "reset.tremor.yaml",
        tmp_path,
        measure=lambda: Counter(get()[0] for _ in range(200)),
    )
    assert code == 0
    assert report["verdict"] == "held", report["probeResults"]
    # 40 expected. Outside 15 to 75 would be a one in a hundred thousand accident.
    assert set(seen) == {200, 0}
    assert 15 <= seen[0] <= 75, seen
    lh.wait(lambda: all(quick() for _ in range(20)), 30, "the resets to stop")


def test_an_abort_condition_ends_the_fault_early(tmp_path: Path) -> None:
    experiment = _variant(
        tmp_path,
        "reset.tremor.yaml",
        fault=_fault("tcp-timeout"),
        abortConditions=[{"probe": "shop-responds", "consecutiveFailures": 2}],
        duration="300s",
    )
    started = time.monotonic()
    code, report, _ = _run(experiment, tmp_path / "reports", "--expect", "aborted")
    assert time.monotonic() - started < 180
    assert code == 0
    assert report["status"] == "aborted"
    assert report["restore"]["ok"] is True
    lh.wait(quick, 10, "the shop to answer again")


def test_recover_ends_the_fault_after_sigkill(tmp_path: Path) -> None:
    experiment = _variant(tmp_path, "latency.tremor.yaml", duration="300s")
    lh.kill_mid_fault(experiment, CONTEXT, tmp_path / "r", slow)
    assert all(toxics())
    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered"
    assert report["outcomes"][0]["result"] == "undone"
    lh.wait(quick, 10, "connections to be quick again")
    lh.assert_clean(CONTEXT)


def test_the_timer_ends_the_fault_if_nobody_recovers(tmp_path: Path) -> None:
    """Killed outright, and no ``tremor recover``: only the Job in the cluster is left."""
    experiment = _variant(tmp_path, "latency.tremor.yaml", duration="5s")
    lh.kill_mid_fault(experiment, CONTEXT, tmp_path / "r", slow)
    assert all(toxics())
    # It fires 155 seconds after it was made, however long it took to start.
    lh.wait(lambda: toxics() == [[], []], 200, "the timer to clear the toxics")
    lh.wait(quick, 10, "connections to be quick again")
    # The ledger entry is still open, and recover finds the work done.
    (report,) = lh.recover(CONTEXT)["results"]
    assert report["outcomes"][0]["result"] == "already-undone"
    lh.assert_clean(CONTEXT)


def test_a_proxy_somebody_else_is_testing_is_left_alone(tmp_path: Path) -> None:
    pod = pods()[0]
    toxic = {"name": "theirs", "type": "latency", "attributes": {"latency": 1}}
    kubectl("create", "--raw", _path(pod), "-f", "-", stdin=json.dumps(toxic))
    try:
        argv = ["run", str(EXAMPLES / "latency.tremor.yaml"), "--context", CONTEXT, "--yes"]
        assert cli.main([*argv, "--report-dir", str(tmp_path)]) != 0
        assert sorted(toxics()) == [[], ["theirs"]]
        (path,) = tmp_path.rglob("report.json")
        assert "theirs" in path.read_text(encoding="utf-8")
    finally:
        kubectl("delete", "--raw", f"{_path(pod)}/theirs")
