"""An attack step obeys ``--dry-run``, the kill switch, change windows and cluster pins."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import kubernetes.client
import pytest

from tremor import attack_executor, attack_probe_pod, attack_run, cli, decoy_setup, kube
from tremor.killswitch import HaltFlag
from tremor.ledger import RESOLVED
from tremor.toolconfig import load_tool_config

from .freezes import frozen_today, use_config
from .killswitch_fakes import MemorySwitch

EXPERIMENT = """\
apiVersion: tremor/v1alpha1
kind: Experiment
metadata: {name: list-secrets-is-noticed}
hypothesis: A decoy account listing secrets is noticed
steadyState:
  allowedHosts: [127.0.0.1]
  probes: [{name: demo, type: http, url: "http://127.0.0.1:30080/"}]
fault: {type: attack-step, step: list-secrets}
blastRadius: {namespace: tremor-decoy}
abortConditions: [{probe: demo, consecutiveFailures: 3}]
duration: 30s
restore: {timeoutSeconds: 90}
"""

APPROVERS = "approvals: {approvers: [sam]}\n"


class NotFound(kubernetes.client.exceptions.ApiException):
    def __init__(self) -> None:
        super().__init__(status=404)


class Cluster:
    """Records everything an attack run would change or send."""

    def __init__(self) -> None:
        self.changes: list[str] = []
        self.switch = MemorySwitch()
        #: Turns the switch on while the range is being built.
        self.halt_during_setup = False


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Cluster:
    fake = Cluster()
    use_config(tmp_path, monkeypatch, APPROVERS)
    monkeypatch.setenv("TREMOR_ATTACK_CONTROL_NAMESPACE", "control")
    monkeypatch.setenv("TREMOR_PROBE_IMAGE", "probe:latest")
    monkeypatch.setenv("TREMOR_ATTACK_PROBES", "db=10.0.0.1:5432")
    monkeypatch.setattr(cli, "require_approval", lambda *_: SimpleNamespace(approved_by="sam"))
    monkeypatch.setattr(cli, "current_context", lambda: "kind-x")

    def read_namespace(*_: Any) -> None:
        raise NotFound

    core = SimpleNamespace(read_namespace=read_namespace)
    client = SimpleNamespace(configuration=SimpleNamespace(host="https://x", ssl_ca_cert=None))
    monkeypatch.setattr(kube, "api_client", lambda *_: client)
    monkeypatch.setattr(kubernetes.client, "CoreV1Api", lambda *_: core)
    monkeypatch.setattr(kubernetes.client, "AdmissionregistrationV1Api", lambda *_: None)
    monkeypatch.setattr(cli, "build_kill_switch", lambda *_: fake.switch)

    record = SimpleNamespace(
        record=lambda _a: fake.changes.append("ledger"),
        close=lambda: None,
        leave_open=lambda _d: None,
    )
    ledger = SimpleNamespace(open=lambda **_: record)
    monkeypatch.setattr(cli, "_ledger_preflight", lambda *_: ledger)

    def apply_setup(*_: Any) -> None:
        fake.changes.append("range")
        if fake.halt_during_setup:
            fake.switch.flag = HaltFlag(reason="stop now")

    def undo(_action: Any) -> tuple[Any, str]:
        fake.changes.append("removed")
        return next(iter(RESOLVED)), "removed"

    def run_step(*_: Any, **kwargs: Any) -> Path:
        kwargs["send"]("GET", "/api/v1/namespaces/tremor-decoy/secrets", None)
        fake.changes.append("step")
        return tmp_path / "attack.json"

    monkeypatch.setattr(decoy_setup, "apply_setup", apply_setup)
    monkeypatch.setattr(decoy_setup, "mint_decoy_token", lambda *_: "token")
    monkeypatch.setattr(decoy_setup, "mint_token", lambda *_, **__: "token")
    monkeypatch.setattr(decoy_setup, "delete_decoy_range_undoer", lambda *_: undo)
    monkeypatch.setattr(attack_probe_pod, "pod_probes", lambda *_, **__: None)
    monkeypatch.setattr(attack_run, "run_attack_experiment", run_step)
    monkeypatch.setattr(attack_executor, "live_send", lambda *_: lambda *__: (403, ""))
    for name in ("live_runner_send", "live_exec", "live_anonymous_send"):
        monkeypatch.setattr(attack_executor, name, lambda *_: lambda *__: (403, ""))
    return fake


def _run(tmp_path: Path, *extra: str) -> int:
    file = tmp_path / "attack.yaml"
    file.write_text(EXPERIMENT, encoding="utf-8")
    reports = str(tmp_path / "reports")
    return cli.main(["run", str(file), "--approved", "--report-dir", reports, *extra])


def test_the_fake_cluster_runs_a_step(cluster: Cluster, tmp_path: Path) -> None:
    assert _run(tmp_path) == 0
    assert cluster.changes == ["ledger", "range", "step", "removed"]


def test_a_dry_run_changes_nothing(
    cluster: Cluster, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(tmp_path, "--dry-run") == 0
    assert cluster.changes == []
    assert "dry run" in capsys.readouterr().out


@pytest.mark.parametrize("extra", [(), ("--dry-run",)])
def test_the_kill_switch_refuses_an_attack_step(
    cluster: Cluster,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, ...],
) -> None:
    cluster.switch.flag = HaltFlag(reason="checkout is down")
    assert _run(tmp_path, *extra) == 2
    assert cluster.changes == []
    assert "kill switch is on" in capsys.readouterr().err


def test_a_switch_turned_on_mid_run_stops_the_step_and_removes_the_range(
    cluster: Cluster, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cluster.halt_during_setup = True
    assert _run(tmp_path) == 1
    assert cluster.changes == ["ledger", "range", "removed"]
    assert "stop now" in capsys.readouterr().err


@pytest.mark.parametrize("extra", [(), ("--dry-run",)])
def test_a_change_window_refuses_an_attack_step(
    cluster: Cluster,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra: tuple[str, ...],
) -> None:
    use_config(tmp_path, monkeypatch, frozen_today(APPROVERS))
    assert load_tool_config().change_windows.freezes
    assert _run(tmp_path, *extra) == 2
    assert cluster.changes == []
    assert "release-week" in capsys.readouterr().err


def test_a_cluster_pin_refuses_an_attack_step(
    cluster: Cluster,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    uid = "11111111-1111-1111-1111-111111111111"
    pin = f"allowedContexts: [{{name: kind-x, clusterUid: {uid}}}]\n"
    use_config(tmp_path, monkeypatch, APPROVERS + pin)
    monkeypatch.setattr(cli, "read_cluster_uid", lambda *_: "22222222-2222-2222-2222-222222222222")
    assert _run(tmp_path) == 2
    assert cluster.changes == []
    assert "nothing was run" in capsys.readouterr().err
