"""HTTP faults through a real Istio mesh on kind: ``make e2e-istio``.

Each test measures what a caller in the mesh gets while the fault is on.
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
from tremor.resources import to_flat

from . import ledger_helpers as lh

pytestmark = [
    pytest.mark.istio,
    pytest.mark.skipif(os.environ.get("TREMOR_ISTIO") != "1", reason="TREMOR_ISTIO=1 not set"),
]

CONTEXT = "kind-tremor"
NS = "tremor-mesh"
AMBIENT = "tremor-ambient"
STOREFRONT = "http://127.0.0.1:30083/"
EXAMPLES = Path(__file__).parents[2] / "examples" / "kind" / "istio"
VS = "virtualservices.networking.istio.io"


def kubectl(*args: str, stdin: str | None = None, namespace: str = NS) -> str:
    out = subprocess.run(  # noqa: S603
        ["kubectl", "--context", CONTEXT, "-n", namespace, *args],  # noqa: S607
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        timeout=240,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


def routing(namespace: str = NS) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = json.loads(kubectl("get", VS, "-o", "json", namespace=namespace))[
        "items"
    ]
    return items


def faulted(namespace: str = NS) -> bool:
    return any("fault" in r for vs in routing(namespace) for r in vs["spec"]["http"])


def get(path: str = "") -> tuple[int, float]:
    """Status and seconds taken by a page that has to call checkout."""
    started = time.monotonic()
    try:
        with urllib.request.urlopen(STOREFRONT + path, timeout=20) as response:  # noqa: S310
            response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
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
    lh.wait(lambda: all(quick() for _ in range(5)), 120, "the storefront to answer")
    yield
    assert routing() == []


def _variant(tmp_path: Path, example: str, **changes: Any) -> Path:
    data = to_flat(yaml.safe_load((EXAMPLES / example).read_text("utf-8")))
    for key, value in changes.items():
        data[key] = {**data[key], **value} if isinstance(value, dict) else value
    path = tmp_path / "variant.tremor.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _run(
    experiment: Path,
    reports: Path,
    *extra: str,
    measure: Callable[[], Any] = lambda: None,
    namespace: str = NS,
) -> tuple[int, dict[str, Any], Any]:
    """Run the experiment, calling ``measure`` once the fault is in the routing."""
    measured: list[Any] = []

    def watch() -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if faulted(namespace):
                measured.append(measure())
                return
            time.sleep(0.5)

    watcher = threading.Thread(target=watch)
    watcher.start()
    argv = ["run", str(experiment), "--context", CONTEXT, "--yes", "--report-dir", str(reports)]
    code = cli.main([*argv, *extra])
    watcher.join()
    (path,) = reports.rglob("report.json")
    assert measured, "the fault was never seen"
    return code, json.loads(path.read_text(encoding="utf-8")), measured[0]


def _slow_requests() -> list[float]:
    lh.wait(slow, 15, "requests to slow down")
    return [get()[1] for _ in range(5)]


def test_a_delay_slows_the_callers_of_a_service(tmp_path: Path) -> None:
    code, report, taken = _run(EXAMPLES / "delay.tremor.yaml", tmp_path, measure=_slow_requests)
    assert quick(), "a finished run must leave no slow requests behind"
    assert code == 0
    assert report["verdict"] == "held", report["probeResults"]
    assert report["injection"]["engine"] == "istio"
    assert report["injection"]["targets"] == ["service/checkout"]
    assert report["injection"]["details"]["change"] == "created"
    assert report["restore"]["ok"] is True
    assert min(taken) > 0.49, taken


def test_an_abort_answers_a_share_of_requests_with_an_error(tmp_path: Path) -> None:
    def measure() -> Any:
        # One request a second would miss a 20% share for 15 seconds in one run out of 28.
        lh.wait(lambda: any(get()[0] == 503 for _ in range(10)), 15, "the first error")
        return Counter(get()[0] for _ in range(200))

    code, report, seen = _run(EXAMPLES / "abort.tremor.yaml", tmp_path, measure=measure)
    assert code == 0
    assert report["verdict"] == "held", report["probeResults"]
    # 40 expected. Outside 15 to 75 would be a one in a hundred thousand accident.
    assert set(seen) == {200, 503}
    assert 15 <= seen[503] <= 75, seen
    assert all(quick() for _ in range(20))


def test_an_abort_condition_ends_the_fault_early(tmp_path: Path) -> None:
    experiment = _variant(
        tmp_path,
        "abort.tremor.yaml",
        fault={"percent": 100},
        abortConditions=[{"probe": "storefront-responds", "consecutiveFailures": 2}],
        duration="300s",
    )
    started = time.monotonic()
    code, report, _ = _run(experiment, tmp_path / "reports", "--expect", "aborted")
    assert time.monotonic() - started < 120
    assert code == 0
    assert report["status"] == "aborted"
    assert report["restore"]["ok"] is True
    assert quick()


def test_recover_ends_the_fault_after_sigkill(tmp_path: Path) -> None:
    experiment = _variant(tmp_path, "delay.tremor.yaml", duration="300s")
    lh.kill_mid_fault(experiment, CONTEXT, tmp_path / "r", slow)
    assert slow()
    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered"
    assert report["outcomes"][0]["result"] == "undone"
    lh.wait(quick, 15, "requests to be quick again")
    lh.assert_clean(CONTEXT)


@pytest.fixture
def teams_routing() -> Iterator[dict[str, Any]]:
    """What a team might have delivered for checkout. Yields the VirtualService."""
    to_checkout = [{"destination": {"host": "checkout"}}]
    body = {
        "apiVersion": "networking.istio.io/v1",
        "kind": "VirtualService",
        "metadata": {"name": "checkout", "namespace": NS},
        "spec": {
            "hosts": ["checkout"],
            "http": [
                {"match": [{"uri": {"exact": "/old"}}], "redirect": {"uri": "/"}},
                {
                    "match": [{"uri": {"prefix": "/api"}}],
                    "rewrite": {"uri": "/"},
                    "route": to_checkout,
                },
                {"route": to_checkout, "timeout": "5s"},
            ],
        },
    }
    kubectl("apply", "-f", "-", stdin=yaml.safe_dump(body))
    try:
        lh.wait(lambda: get("api")[0] == 200, 30, "the team's routing to apply")
        yield routing()[0]
    finally:
        kubectl("delete", VS, "checkout")


def test_existing_routing_is_left_alone_unless_the_experiment_says_so(
    teams_routing: dict[str, Any], tmp_path: Path
) -> None:
    argv = ["run", str(EXAMPLES / "delay.tremor.yaml"), "--context", CONTEXT, "--yes"]
    assert cli.main([*argv, "--report-dir", str(tmp_path)]) != 0
    assert routing() == [teams_routing]
    (path,) = tmp_path.rglob("report.json")
    assert "patchExisting" in path.read_text(encoding="utf-8")


def test_a_fault_in_existing_routing_leaves_it_as_it_was(
    teams_routing: dict[str, Any], tmp_path: Path
) -> None:
    def measure() -> Any:
        return _slow_requests(), get("api")

    experiment = _variant(tmp_path, "delay.tremor.yaml", fault={"patchExisting": True})
    code, report, (taken, api) = _run(experiment, tmp_path / "reports", measure=measure)
    assert code == 0
    assert report["verdict"] == "held", report["probeResults"]
    assert report["injection"]["details"]["change"] == "patched"
    assert report["injection"]["details"]["routes"] == "2 of 3"
    assert min(taken) > 0.49, taken
    # The team's own route is still in force, and slow as well.
    assert api[0] == 200
    assert api[1] > 0.49, api
    (after,) = routing()
    assert after["spec"] == teams_routing["spec"]
    assert after["metadata"].get("labels") == teams_routing["metadata"].get("labels")
    assert quick()


def test_recover_puts_existing_routing_back_after_sigkill(
    teams_routing: dict[str, Any], tmp_path: Path
) -> None:
    changes = {"fault": {"patchExisting": True}, "duration": "300s"}
    experiment = _variant(tmp_path, "delay.tremor.yaml", **changes)
    lh.kill_mid_fault(experiment, CONTEXT, tmp_path / "r", slow)
    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered"
    assert report["outcomes"][0]["result"] == "undone"
    assert routing()[0]["spec"] == teams_routing["spec"]
    lh.wait(quick, 15, "requests to be quick again")
    lh.assert_clean(CONTEXT)


# --- ambient mode ---------------------------------------------------------------------


@pytest.fixture
def ambient() -> Iterator[None]:
    """The example app again, with no sidecars and a waypoint in front of checkout."""
    docs = list(yaml.safe_load_all((EXAMPLES / "app.yaml").read_text("utf-8")))
    for doc in docs:
        if doc["kind"] == "Namespace":
            labels = {"istio.io/dataplane-mode": "ambient", "istio.io/use-waypoint": "waypoint"}
            doc["metadata"] = {"name": AMBIENT, "labels": labels}
            continue
        doc["metadata"]["namespace"] = AMBIENT
        if doc["kind"] == "Service":
            doc["spec"].pop("type", None)
            for port in doc["spec"]["ports"]:
                port.pop("nodePort", None)
    waypoint = {
        "apiVersion": "gateway.networking.k8s.io/v1",
        "kind": "Gateway",
        "metadata": {"name": "waypoint", "namespace": AMBIENT},
        "spec": {
            "gatewayClassName": "istio-waypoint",
            "listeners": [{"name": "mesh", "port": 15008, "protocol": "HBONE"}],
        },
    }
    kubectl("apply", "-f", "-", stdin=yaml.safe_dump_all([*docs, waypoint]), namespace=AMBIENT)
    try:
        for name in ("checkout", "storefront"):
            kubectl("rollout", "status", f"deploy/{name}", "--timeout=180s", namespace=AMBIENT)
        kubectl(
            "wait",
            "gateway/waypoint",
            "--for=condition=Programmed",
            "--timeout=180s",
            namespace=AMBIENT,
        )
        lh.wait(lambda: _ambient_call()[0] == 200, 60, "checkout to answer through the waypoint")
        yield
    finally:
        kubectl("delete", "namespace", AMBIENT)


def _ambient_call() -> tuple[int, float]:
    """Status, or 0 for no answer, and seconds taken, as the storefront sees checkout."""
    call = "curl -s -o /dev/null -w '%{http_code} %{time_total}' http://checkout/ || true"
    out = kubectl("exec", "deploy/storefront", "--", "sh", "-c", call, namespace=AMBIENT)
    status, taken = out.split()
    return int(status), float(taken)


def test_a_waypoint_applies_the_fault_in_ambient_mode(ambient: None, tmp_path: Path) -> None:
    def measure() -> list[tuple[int, float]]:
        lh.wait(lambda: _ambient_call()[1] > 0.45, 15, "requests to slow down")
        return [_ambient_call() for _ in range(5)]

    workload = {"kind": "Deployment", "name": "checkout"}
    replicas = {"type": "kubernetes", "check": "available-replicas", "workload": workload}
    experiment = _variant(
        tmp_path,
        "delay.tremor.yaml",
        steadyState={"probes": [{"name": "up", **replicas, "comparator": ">=", "threshold": 2}]},
        blastRadius={"namespace": AMBIENT},
        abortConditions=[{"probe": "up", "consecutiveFailures": 3}],
    )
    code, report, taken = _run(experiment, tmp_path / "reports", measure=measure, namespace=AMBIENT)
    assert code == 0
    assert report["verdict"] == "held", report["probeResults"]
    assert all(status == 200 and t > 0.49 for status, t in taken), taken
    assert routing(AMBIENT) == []
    assert _ambient_call()[1] < 0.3
