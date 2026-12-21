"""End-to-end control-plane faults against the single-node kind cluster.

Opt-in: set TREMOR_KIND_CONTROL_PLANE=1 after `make kind-up` (see README). These
tests stop kube-scheduler and kube-controller-manager on the kind control plane and
check that Tremor, or its backstop timer, brings them back. They need docker on the
same host as kind. Never point this at a cluster you do not own.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.engines.control_plane import MANIFEST_DIR, PARKED_DIR
from tremor.resources import to_flat

from . import ledger_helpers as lh

pytestmark = [
    pytest.mark.kind_control_plane,
    pytest.mark.skipif(
        os.environ.get("TREMOR_KIND_CONTROL_PLANE") != "1",
        reason="TREMOR_KIND_CONTROL_PLANE=1 not set",
    ),
]

CONTEXT = "kind-tremor"
NODE = "tremor-control-plane"
EXAMPLES = Path(__file__).parents[2] / "examples" / "kind" / "control-plane"


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        f"allowedContexts: [{CONTEXT}]\ncontrolPlaneFaults:\n  enabled: {str(enabled).lower()}\n",
        encoding="utf-8",
    )
    path.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(path))
    return path


def _core() -> Any:
    from kubernetes import client, config

    config.load_kube_config(context=CONTEXT)  # type: ignore[no-untyped-call]
    return client.CoreV1Api()


def _component_ready(component: str) -> bool | None:
    """True if Ready, False if present but not Ready, None if absent."""
    try:
        pod = _core().read_namespaced_pod(f"{component}-{NODE}", "kube-system")
    except Exception as exc:
        if getattr(exc, "status", None) == 404:
            return None
        raise
    return any(c.type == "Ready" and c.status == "True" for c in pod.status.conditions or [])


def _wait(predicate: Any, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(2)
    pytest.fail(f"timed out after {timeout}s waiting for {what}")


def _docker(*args: str) -> subprocess.CompletedProcess[str]:
    docker = shutil.which("docker")
    assert docker, "docker is needed on the host that runs kind"
    return subprocess.run(  # noqa: S603 (fixed arguments)
        [docker, *args], capture_output=True, text=True, check=False
    )


def _manifest_in_place(component: str) -> bool:
    return _docker("exec", NODE, "ls", f"{MANIFEST_DIR}/{component}.yaml").returncode == 0


def _parked() -> str:
    out = _docker("exec", NODE, "sh", "-c", f"ls -A {PARKED_DIR} 2>/dev/null || true")
    assert out.returncode == 0, out.stderr
    return out.stdout.strip()


@pytest.fixture(autouse=True)
def _healthy_after() -> Any:
    yield
    # Whatever a test did, leave both components in place for the next one.
    for component in ("kube-scheduler", "kube-controller-manager"):
        _wait(lambda c=component: _component_ready(c) is True, 180, f"{component} Ready")


def _run(file: Path, tmp_path: Path) -> tuple[int, dict[str, Any] | None, int]:
    out = tmp_path / "reports"
    code = cli.main(["run", str(file), "--context", CONTEXT, "--report-dir", str(out), "--yes"])
    reports = list(out.rglob("report.json"))
    data = json.loads(reports[0].read_text(encoding="utf-8")) if reports else None
    return code, data, len(reports)


@pytest.mark.parametrize(
    ("file", "component"),
    [
        ("stop-controller-manager.tremor.yaml", "kube-controller-manager"),
        ("stop-scheduler.tremor.yaml", "kube-scheduler"),
    ],
)
def test_stop_holds_and_restores(
    file: str, component: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, enabled=True)
    code, data, count = _run(EXAMPLES / file, tmp_path)

    assert data is not None
    assert count == 1, "the final record replaces the in-progress one"
    assert data["status"] == "completed", data.get("abortReason") or data.get("error")
    assert data["verdict"] == "held"
    assert code == 0
    assert data["injection"]["details"]["component"] == component
    assert data["injection"]["details"]["stoppedAfterSeconds"] >= 0
    assert data["restore"]["ok"] is True
    assert _component_ready(component) is True
    assert _manifest_in_place(component)
    assert _parked() == ""


def test_refused_unless_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, enabled=False)
    code, data, _ = _run(EXAMPLES / "stop-scheduler.tremor.yaml", tmp_path)
    assert code == 2
    assert data is None
    assert _component_ready("kube-scheduler") is True


def test_backstop_restores_after_sigkill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Kill Tremor outright mid-fault. The timer inside the node must restart the scheduler."""
    config = _config(tmp_path, monkeypatch, enabled=True)
    data = to_flat(
        yaml.safe_load((EXAMPLES / "stop-scheduler.tremor.yaml").read_text(encoding="utf-8"))
    )
    # Long enough that Tremor is still holding the fault when it is killed.
    data["duration"] = "60s"
    data["restore"] = {"timeoutSeconds": 30}
    exp = tmp_path / "short.tremor.yaml"
    exp.write_text(yaml.safe_dump(data), encoding="utf-8")
    out = tmp_path / "reports"
    argv = [sys.executable, "-m", "tremor.cli", "run", str(exp), "--context", CONTEXT]
    argv += ["--report-dir", str(out), "--yes"]
    proc = subprocess.Popen(argv, env=dict(os.environ, TREMOR_CONFIG=str(config)))  # noqa: S603
    try:
        _wait(lambda: _component_ready("kube-scheduler") is None, 90, "the scheduler to stop")
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    (record,) = out.rglob("report.json")
    left = json.loads(record.read_text(encoding="utf-8"))
    assert left["status"] == "in-progress"
    assert left["restore"]["manualActions"]
    assert "docker exec" in left["restore"]["manualActions"][0]
    assert not _manifest_in_place("kube-scheduler")

    # Backstop fires after duration + restore timeout + margin (60 + 30 + 30 seconds),
    # counted from injection.
    _wait(lambda: _manifest_in_place("kube-scheduler"), 180, "the backstop to move it back")
    _wait(lambda: _component_ready("kube-scheduler") is True, 120, "the scheduler Ready")
    assert _parked() == ""

    # The ledger entry is still open. recover finds the manifest back and closes it.
    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered"
    assert [o["result"] for o in report["outcomes"]] == ["already-undone"]
    lh.assert_clean(CONTEXT)


def test_recover_restarts_component_after_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kill Tremor outright mid-fault and run recover before the backstop fires."""
    lh.assert_clean(CONTEXT)
    config = _config(tmp_path, monkeypatch, enabled=True)
    data = to_flat(
        yaml.safe_load((EXAMPLES / "stop-scheduler.tremor.yaml").read_text(encoding="utf-8"))
    )
    data["duration"] = "60s"
    data["restore"] = {"timeoutSeconds": 30}
    exp = tmp_path / "short.tremor.yaml"
    exp.write_text(yaml.safe_dump(data), encoding="utf-8")

    lh.kill_mid_fault(
        exp,
        CONTEXT,
        tmp_path / "reports",
        lambda: _component_ready("kube-scheduler") is None,
        env={"TREMOR_CONFIG": str(config)},
    )
    assert not _manifest_in_place("kube-scheduler")
    (open_entry,) = lh.entries(CONTEXT)
    (action,) = open_entry.entry.actions
    assert action.kind == "restore-manifest"

    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered"
    assert [o["result"] for o in report["outcomes"]] == ["undone"]
    assert _manifest_in_place("kube-scheduler")
    _wait(lambda: _component_ready("kube-scheduler") is True, 120, "the scheduler Ready")
    assert _parked() == ""
    lh.assert_clean(CONTEXT)
