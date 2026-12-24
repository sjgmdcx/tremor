"""HTTP faults through a real Envoy Gateway on kind: ``make e2e-envoy-gateway``.

Each test measures what the gateway answers while the fault is on. The shop runs in a
namespace that enforces Pod Security "restricted", with nothing privileged added to it.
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
    pytest.mark.envoy_gateway,
    pytest.mark.skipif(
        os.environ.get("TREMOR_ENVOY_GATEWAY") != "1", reason="TREMOR_ENVOY_GATEWAY=1 not set"
    ),
]

CONTEXT = "kind-tremor"
NS = "tremor-edge"
SHOP = "http://127.0.0.1:30082/"
EXAMPLES = Path(__file__).parents[2] / "examples" / "kind" / "envoy-gateway"
POLICIES = "backendtrafficpolicies.gateway.envoyproxy.io"


def kubectl(*args: str, stdin: str | None = None) -> str:
    out = subprocess.run(  # noqa: S603
        ["kubectl", "--context", CONTEXT, "-n", NS, *args],  # noqa: S607
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr
    return out.stdout


def policies() -> list[str]:
    """Tremor's own, not the one the platform team set on the Gateway."""
    found = kubectl("get", POLICIES, "-l", "app.kubernetes.io/managed-by=tremor", "-o", "name")
    return found.split()


def get(path: str = "") -> tuple[int, str, float]:
    """Status, body and seconds taken."""
    started = time.monotonic()
    try:
        with urllib.request.urlopen(SHOP + path, timeout=20) as response:  # noqa: S310
            status, body = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read()
    except OSError:
        return 0, "", time.monotonic() - started
    return status, body.decode(), time.monotonic() - started


def quick() -> bool:
    status, _, taken = get()
    return status == 200 and taken < 0.3


def slow() -> bool:
    return get()[2] > 0.45


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    lh.assert_clean(CONTEXT)
    lh.wait(lambda: all(quick() for _ in range(5)), 120, "the shop to answer through the gateway")
    yield
    assert policies() == []


def _variant(tmp_path: Path, example: str, **changes: Any) -> Path:
    data = to_flat(yaml.safe_load((EXAMPLES / example).read_text("utf-8")))
    for key, value in changes.items():
        data[key] = {**data[key], **value} if isinstance(value, dict) else value
    path = tmp_path / "variant.tremor.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _run(
    experiment: Path, reports: Path, *extra: str, measure: Callable[[], Any] = lambda: None
) -> tuple[int, dict[str, Any], Any]:
    """Run the experiment, calling ``measure`` once the policy is there."""
    measured: list[Any] = []

    def watch() -> None:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if policies():
                measured.append(measure())
                return
            time.sleep(0.5)

    watcher = threading.Thread(target=watch)
    watcher.start()
    argv = ["run", str(experiment), "--context", CONTEXT, "--yes", "--report-dir", str(reports)]
    code = cli.main([*argv, *extra])
    watcher.join()
    (path,) = reports.rglob("report.json")
    assert measured, "the policy was never seen"
    return code, json.loads(path.read_text(encoding="utf-8")), measured[0]


def test_a_delay_slows_every_request_and_leaves_the_gateways_policy_on(tmp_path: Path) -> None:
    def measure() -> Any:
        lh.wait(slow, 10, "requests to slow down")
        return [get()[2] for _ in range(5)], get("missing")

    code, report, (taken, missing) = _run(EXAMPLES / "delay.tremor.yaml", tmp_path, measure=measure)
    assert code == 0
    assert report["verdict"] == "held", report["probeResults"]
    assert report["injection"]["engine"] == "envoy-gateway"
    assert report["injection"]["targets"] == ["httproute/shop"]
    assert report["injection"]["details"]["gateways"] == [f"{NS}/edge"]
    assert len(report["injection"]["details"]["podsBehind"]) == 2
    assert report["restore"]["ok"] is True
    assert min(taken) > 0.49, taken
    assert missing[:2] == (404, "no such page in this shop")
    lh.wait(quick, 10, "requests to be quick again")


def test_an_abort_answers_a_share_of_requests_with_an_error(tmp_path: Path) -> None:
    def measure() -> Any:
        # Twenty tries a second: one in five fails, so one try each would miss 3 runs in 100.
        lh.wait(lambda: any(get()[0] == 503 for _ in range(20)), 15, "the first error")
        return Counter(get()[0] for _ in range(200))

    code, report, seen = _run(EXAMPLES / "abort.tremor.yaml", tmp_path, measure=measure)
    assert code == 0
    assert report["verdict"] == "held", report["probeResults"]
    # 40 expected. Outside 15 to 75 would be a one in a hundred thousand accident.
    assert set(seen) == {200, 503}
    assert 15 <= seen[503] <= 75, seen
    lh.wait(lambda: all(quick() for _ in range(20)), 30, "the errors to stop")


def test_an_abort_condition_ends_the_fault_early(tmp_path: Path) -> None:
    experiment = _variant(
        tmp_path,
        "abort.tremor.yaml",
        fault={"percent": 100},
        abortConditions=[{"probe": "shop-responds", "consecutiveFailures": 2}],
        duration="300s",
    )
    started = time.monotonic()
    code, report, _ = _run(experiment, tmp_path / "reports", "--expect", "aborted")
    assert time.monotonic() - started < 120
    assert code == 0
    assert report["status"] == "aborted"
    assert report["restore"]["ok"] is True
    lh.wait(quick, 10, "the shop to answer again")


def test_recover_ends_the_fault_after_sigkill(tmp_path: Path) -> None:
    experiment = _variant(tmp_path, "delay.tremor.yaml", duration="300s")
    lh.kill_mid_fault(experiment, CONTEXT, tmp_path / "r", slow)
    assert slow()
    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered"
    assert report["outcomes"][0]["result"] == "undone"
    lh.wait(quick, 10, "requests to be quick again")
    lh.assert_clean(CONTEXT)


def test_a_route_with_its_own_policy_is_left_alone(tmp_path: Path) -> None:
    target = {"group": "gateway.networking.k8s.io", "kind": "HTTPRoute", "name": "shop"}
    policy = {
        "apiVersion": "gateway.envoyproxy.io/v1alpha1",
        "kind": "BackendTrafficPolicy",
        "metadata": {"name": "team-policy", "namespace": NS},
        "spec": {"targetRefs": [target], "retry": {"numRetries": 1}},
    }
    kubectl("apply", "-f", "-", stdin=yaml.safe_dump(policy))
    try:
        argv = ["run", str(EXAMPLES / "delay.tremor.yaml"), "--context", CONTEXT, "--yes"]
        assert cli.main([*argv, "--report-dir", str(tmp_path)]) != 0
        assert policies() == []
        (path,) = tmp_path.rglob("report.json")
        assert "team-policy" in path.read_text(encoding="utf-8")
    finally:
        kubectl("delete", POLICIES, "team-policy")
