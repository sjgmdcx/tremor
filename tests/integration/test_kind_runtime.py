"""Real chaosd faults on a kind worker: containerd outages and host stress.

Opt-in: set TREMOR_KIND_RUNTIME=1 and TREMOR_CHAOSD_BIN to a statically linked
chaosd with stress-ng and memStress in the same directory, after `make kind-nodes-up`
and `make nodes-demo-up` (see README). `make e2e-runtime` fetches all three. The kind
worker runs systemd and containerd, so the unit that is stopped, the timer that
brings it back and chaosd's HTTPS API are all the real ones. CRI-O is not covered.
Never point this at a cluster you do not own.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.live import clusters
from tremor import cli
from tremor.apigroup import api_group
from tremor.resources import to_flat

from . import ledger_helpers as lh

pytestmark = [
    pytest.mark.kind_runtime,
    pytest.mark.skipif(
        os.environ.get("TREMOR_KIND_RUNTIME") != "1", reason="TREMOR_KIND_RUNTIME=1 not set"
    ),
]

CONTEXT = "kind-tremor-nodes"
WORKER = "tremor-nodes-worker"
EXAMPLE = Path(__file__).parents[2] / "examples" / "kind" / "nodes"
EXAMPLE = EXAMPLE / "runtime-outage-worker.tremor.yaml"
CERT_DIR = "/etc/chaosd"


def _sh(*argv: str, check: bool = True) -> str:
    done = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=120)  # noqa: S603
    if check:
        assert done.returncode == 0, f"{argv}: {done.stdout}{done.stderr}"
    return done.stdout.strip()


def _on_node(*argv: str, check: bool = True) -> str:
    return _sh("docker", "exec", WORKER, *argv, check=check)


def _active() -> bool:
    return _on_node("systemctl", "is-active", "containerd", check=False) == "active"


def _frozen() -> bool:
    pid = _on_node("systemctl", "show", "-p", "MainPID", "--value", "containerd")
    status = _on_node("cat", f"/proc/{pid}/status", check=False)
    return any(line.startswith("State:\tT") for line in status.splitlines())


def _core() -> Any:
    from kubernetes import client, config

    config.load_kube_config(context=CONTEXT)  # type: ignore[no-untyped-call]
    return client.CoreV1Api()


def _node_ready() -> bool:
    conditions = _core().read_node(WORKER).status.conditions
    return any(c.type == "Ready" and c.status == "True" for c in conditions)


def _healthy() -> bool:
    # The not-ready taint can outlast the Ready condition by a few seconds, and a
    # tainted node does not count as somewhere pods could run.
    return _active() and _node_ready() and not _core().read_node(WORKER).spec.taints


def _certificates(out: Path) -> None:
    def openssl(*args: str) -> None:
        _sh("openssl", *args)

    new_key = ("req", "-newkey", "rsa:2048", "-nodes")
    ca, ca_key = str(out / "ca.pem"), str(out / "ca.key")
    # Python 3.13 verifies strictly and refuses a CA without a key usage extension.
    openssl(
        *new_key, "-x509", "-days", "1", "-subj", "/CN=ca", "-keyout", ca_key, "-out", ca,
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
    )  # fmt: skip
    for name, usage in (("server", "serverAuth"), ("client", "clientAuth")):
        key, csr, ext = (str(out / f"{name}.{suffix}") for suffix in ("key", "csr", "ext"))
        Path(ext).write_text(
            f"subjectAltName=DNS:chaosd.chaos-mesh.org\nextendedKeyUsage={usage}\n",
            encoding="utf-8",
        )
        openssl(*new_key, "-subj", f"/CN={name}", "-keyout", key, "-out", csr)
        openssl(
            "x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key, "-CAcreateserial",
            "-days", "1", "-extfile", ext, "-out", str(out / f"{name}.pem"),
        )  # fmt: skip


def _start_chaosd() -> None:
    _on_node(
        "systemd-run", "--unit=chaosd", "--collect", "--working-directory=/var/lib/chaosd",
        "/usr/local/bin/chaosd", "server", "--enable-pprof=false",
        "--cert", f"{CERT_DIR}/server.pem", "--key", f"{CERT_DIR}/server.key",
        "--CA", f"{CERT_DIR}/ca.pem",
    )  # fmt: skip
    lh.wait(
        lambda: _on_node("bash", "-c", "echo > /dev/tcp/127.0.0.1/31768 && echo up", check=False),
        60,
        "chaosd to listen",
    )


@pytest.fixture(scope="module")
def certs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    out = tmp_path_factory.mktemp("certs")
    _certificates(out)
    _on_node("mkdir", "-p", CERT_DIR, "/var/lib/chaosd")
    for name in ("ca.pem", "server.pem", "server.key"):
        _sh("docker", "cp", str(out / name), f"{WORKER}:{CERT_DIR}/{name}")
    chaosd = Path(os.environ["TREMOR_CHAOSD_BIN"])
    for binary in (chaosd, chaosd.parent / "stress-ng", chaosd.parent / "memStress"):
        _sh("docker", "cp", str(binary), f"{WORKER}:/usr/local/bin/{binary.name}")
    _start_chaosd()
    label = f"{api_group()}/chaos"
    _core().patch_node(WORKER, {"metadata": {"labels": {label: "allowed"}}})
    yield out
    _core().patch_node(WORKER, {"metadata": {"labels": {label: None}}})
    _on_node("systemctl", "start", "containerd", "kubelet", check=False)
    _on_node("systemctl", "stop", "chaosd", check=False)


@pytest.fixture
def tool_config(certs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config.yaml"
    chaosd = {
        "caFile": str(certs / "ca.pem"),
        "certFile": str(certs / "client.pem"),
        "keyFile": str(certs / "client.key"),
    }
    path.write_text(
        yaml.safe_dump({"allowedContexts": [CONTEXT], "chaosd": chaosd}), encoding="utf-8"
    )
    path.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(path))
    lh.wait(_healthy, 180, "the worker to be healthy")
    return path


def _variant(tmp_path: Path, **changes: Any) -> Path:
    data = to_flat(yaml.safe_load(EXAMPLE.read_text(encoding="utf-8")))
    data["fault"].update(changes.pop("fault", {}))
    data.update(changes)
    path = tmp_path / "variant.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def _run_watched(file: Path, tmp_path: Path, watch: Any) -> tuple[dict[str, Any], set[str]]:
    """Run the experiment while another thread notes what it sees on the node."""
    seen: set[str] = set()
    done = threading.Event()

    def watcher() -> None:
        while not done.is_set():
            seen.update(watch())
            time.sleep(2)

    thread = threading.Thread(target=watcher, daemon=True)
    thread.start()
    out = tmp_path / "reports"
    try:
        cli.main(["run", str(file), "--context", CONTEXT, "--report-dir", str(out), "--yes"])
    finally:
        done.set()
        thread.join(timeout=60)
    (report,) = out.rglob("report.json")
    return json.loads(report.read_text(encoding="utf-8")), seen


def _assert_restored(data: dict[str, Any]) -> None:
    assert data["status"] == "completed", data.get("abortReason") or data.get("error")
    _assert_back(data)


def _assert_back(data: dict[str, Any]) -> None:
    assert data["restore"]["ok"] is True, data["restore"]
    assert data["restore"]["manualActions"] == []
    assert _active()
    assert _node_ready()
    assert "tremor-runtime" not in _on_node("systemctl", "list-timers", "--all")
    lh.assert_clean(CONTEXT)


def test_stop_takes_the_node_down_and_restore_brings_it_back(
    tool_config: Path, tmp_path: Path
) -> None:
    def watch() -> Iterator[str]:
        if not _active():
            yield "runtime stopped"
        if not _node_ready():
            yield "node not ready"

    data, seen = _run_watched(EXAMPLE, tmp_path, watch)

    assert seen == {"runtime stopped", "node not ready"}
    assert data["verdict"] == "held", data["probeResults"]
    _assert_restored(data)


def test_freeze_hangs_the_runtime_and_restore_thaws_it(tool_config: Path, tmp_path: Path) -> None:
    def watch() -> Iterator[str]:
        if _frozen():
            yield "runtime frozen"

    file = _variant(tmp_path, fault={"mode": "freeze"}, duration="30s")
    data, seen = _run_watched(file, tmp_path, watch)

    assert seen == {"runtime frozen"}
    assert not _frozen()
    _assert_restored(data)


def test_the_kill_switch_ends_an_outage_early(tool_config: Path, tmp_path: Path) -> None:
    """Tremor brings the runtime back itself, well before the node's timer would."""

    def tremor(*args: str) -> None:
        _sh(sys.executable, "-m", "tremor.cli", *args, "--context", CONTEXT)

    halted: list[float] = []

    def watch() -> Iterator[str]:
        if not halted and not _active():
            yield "runtime stopped"
            halted.append(time.monotonic())
            tremor("halt", "--reason", "outage drill")

    try:
        # The timer would fire 270s after the fault.
        data, seen = _run_watched(_variant(tmp_path, duration="240s"), tmp_path, watch)
        finished = time.monotonic()
    finally:
        tremor("resume")

    assert seen == {"runtime stopped"}
    assert finished - halted[0] < 60
    assert data["status"] == "aborted", data
    assert data["verdict"] == "inconclusive"
    assert "outage drill" in data["abortReason"]
    _assert_back(data)


def test_the_node_restarts_the_runtime_with_tremor_and_chaosd_gone(
    tool_config: Path, tmp_path: Path
) -> None:
    """The guarantee: nothing but the node's own timer is left to bring it back."""
    lh.assert_clean(CONTEXT)
    file = _variant(tmp_path, duration="30s")
    lh.kill_mid_fault(
        file,
        CONTEXT,
        tmp_path / "reports",
        lambda: not _active(),
        env={"TREMOR_CONFIG": str(tool_config)},
    )
    _on_node("systemctl", "stop", "chaosd")

    lh.wait(_active, 120, "the node's timer to restart containerd")
    lh.wait(_node_ready, 180, "the node to be Ready")

    _start_chaosd()
    (report,) = lh.recover(CONTEXT)["results"]
    assert report["decision"] == "recovered", report
    lh.assert_clean(CONTEXT)


def test_an_unlabelled_node_is_refused(tool_config: Path, tmp_path: Path) -> None:
    file = _variant(tmp_path, nodes={"names": [f"{WORKER}2"]})
    out = tmp_path / "reports"
    code = cli.main(["run", str(file), "--context", CONTEXT, "--report-dir", str(out), "--yes"])
    assert code == 1
    (report,) = out.rglob("report.json")
    assert "not labelled" in json.loads(report.read_text(encoding="utf-8"))["error"]


def _stressors() -> str:
    return _on_node("pgrep", "-l", "stress-ng|memStress", check=False)


def _chaosd_section(tool_config: Path) -> dict[str, Any]:
    section: dict[str, Any] = yaml.safe_load(tool_config.read_text(encoding="utf-8"))["chaosd"]
    return section


@pytest.mark.parametrize("stressor", sorted(clusters.STRESS))
def test_host_stress_loads_the_node_and_restore_ends_it(
    tool_config: Path, tmp_path: Path, stressor: str
) -> None:
    """The live chaosd suite's check, and no stressor is left running on the node."""
    seen: set[str] = set()
    done = threading.Event()

    def watch() -> None:
        while not done.wait(2):
            seen.update(_stressors().splitlines())

    watcher = threading.Thread(target=watch, daemon=True)
    with clusters.open_cluster(CONTEXT, node=WORKER) as cluster:
        watcher.start()
        try:
            clusters.check_host_stress(cluster, tmp_path, stressor, _chaosd_section(tool_config))
        finally:
            done.set()
            watcher.join(timeout=30)

    assert seen, "no stressor process was seen on the node"
    assert _stressors() == ""


def test_recover_ends_the_stress_of_a_killed_run(tool_config: Path, tmp_path: Path) -> None:
    fault = {"type": "host-stress", **clusters.STRESS["cpu"][0]}
    with clusters.open_cluster(CONTEXT, node=WORKER) as cluster:
        file = cluster.experiment(tmp_path, fault, nodes={"names": [WORKER]}, duration="120s")
        env = cluster.env(tmp_path, chaosd=_chaosd_section(tool_config))
        lh.kill_mid_fault(file, CONTEXT, tmp_path / "reports", _stressors, env=env)
        assert _stressors(), "the stress should outlive the run that started it"

        (report,) = lh.recover(CONTEXT, env=env)["results"]

        assert report["decision"] == "recovered", report
        assert [o["result"] for o in report["outcomes"]] == ["undone"]
        lh.wait(lambda: not _stressors(), 30, "the stressors to end")
