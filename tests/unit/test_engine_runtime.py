"""Runtime outage: take down containerd or CRI-O on a node, and always get it back."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.apigroup import api_group
from tremor.engines.base import EngineError, UndoAction
from tremor.engines.chaosd import ChaosdAttackFailedError
from tremor.engines.nodes import NodeEngine, NodeGuardError, chaosd_undoer
from tremor.engines.runtime import RESTART_MARGIN_SECONDS, attack_command, recover_command
from tremor.schema import Experiment, parse_experiment
from tremor.toolconfig import ChaosdConfig, NodeFaultConfig, ToolConfig

from .fakes import FakeClock
from .node_fakes import FakeChaosd, FakeNodeCoreApi, make_node, make_node_pod
from .test_engine_nodes import CONTEXT, OUTSIDE

OUTAGE = {"type": "runtime-outage", "runtime": "containerd"}
MTLS = ChaosdConfig(
    ca_file="/etc/tremor/ca.pem",
    cert_file="/etc/tremor/client.pem",
    key_file="/etc/tremor/client-key.pem",
)
UID = "11111111-1111-1111-1111-111111111111"


def _experiment(valid_yaml: str, fault: dict[str, Any], duration: str = "60s") -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault
    data["nodes"] = {"names": ["worker-1"]}
    data["restore"] = {"timeoutSeconds": 30}
    data["duration"] = duration
    return parse_experiment(yaml.safe_dump(data))


def _cluster(
    *,
    allowed: bool = True,
    runtime_version: str = "containerd://2.1.0",
    os_image: str = "Ubuntu 24.04 LTS",
) -> FakeNodeCoreApi:
    target = make_node(
        "worker-1",
        internal_ip="10.0.0.11",
        runtime_version=runtime_version,
        os_image=os_image,
        labels={f"{api_group()}/chaos": "allowed"} if allowed else {},
    )
    return FakeNodeCoreApi(
        nodes=[target, make_node("worker-2", internal_ip="10.0.0.12")],
        pods=[make_node_pod("demo-a", "worker-1"), make_node_pod("demo-b", "worker-2")],
    )


def _engine(api: FakeNodeCoreApi, chaosd: FakeChaosd, tls: ChaosdConfig = MTLS) -> NodeEngine:
    clock = FakeClock()
    return NodeEngine(
        api,
        tool_config=ToolConfig(allowed_contexts=[CONTEXT], chaosd=tls),
        context=CONTEXT,
        runner=OUTSIDE,
        chaosd=chaosd,
        sleep=clock.sleep,
        clock=clock,
    )


# --- schema -----------------------------------------------------------------


def test_runtime_outage_stops_by_default(valid_yaml: str) -> None:
    fault = _experiment(valid_yaml, OUTAGE).fault
    assert fault.type == "runtime-outage"
    assert fault.mode == "stop"


@pytest.mark.parametrize(
    "fault", [{"type": "runtime-outage"}, {**OUTAGE, "runtime": "docker"}, {**OUTAGE, "unit": "x"}]
)
def test_runtime_is_a_fixed_choice(valid_yaml: str, fault: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _experiment(valid_yaml, fault)


def test_outage_ends_before_pods_are_evicted(valid_yaml: str) -> None:
    _experiment(valid_yaml, OUTAGE, "240s")
    with pytest.raises(ValidationError, match="240"):
        _experiment(valid_yaml, OUTAGE, "241s")


# --- guard rails ------------------------------------------------------------


@pytest.mark.parametrize(
    ("api", "match"),
    [
        (_cluster(allowed=False), "not labelled"),
        (_cluster(os_image="Talos (v1.11.0)"), "Talos"),
        (_cluster(runtime_version="cri-o://1.33.0"), "cri-o"),
    ],
)
def test_nodes_that_cannot_take_the_fault_are_refused(
    valid_yaml: str, api: FakeNodeCoreApi, match: str
) -> None:
    chaosd = FakeChaosd()
    with pytest.raises(NodeGuardError, match=match):
        _engine(api, chaosd).inject(_experiment(valid_yaml, OUTAGE))
    assert chaosd.created == []


def test_runtime_outage_needs_a_client_certificate(valid_yaml: str) -> None:
    chaosd = FakeChaosd()
    engine = _engine(_cluster(), chaosd, ChaosdConfig(ca_file="/etc/tremor/ca.pem"))
    with pytest.raises(NodeGuardError, match="certFile"):
        engine.inject(_experiment(valid_yaml, OUTAGE))
    assert chaosd.created == []


def test_dry_run_changes_nothing(valid_yaml: str) -> None:
    chaosd = FakeChaosd()
    injection = _engine(_cluster(), chaosd).inject(_experiment(valid_yaml, OUTAGE), dry_run=True)
    assert injection.details["restartAfterSeconds"] == 60 + RESTART_MARGIN_SECONDS
    assert chaosd.created == []


# --- injection and restore ----------------------------------------------------


def test_outage_is_recorded_sent_and_recovered(valid_yaml: str) -> None:
    chaosd = FakeChaosd()
    engine = _engine(_cluster(), chaosd)
    actions: list[tuple[UndoAction, int]] = []
    engine.set_undo_recorder(lambda a: actions.append((a, len(chaosd.created))), "run0001")
    exp = _experiment(valid_yaml, OUTAGE)
    before = engine.snapshot(exp)

    engine.inject(exp)

    host, body = chaosd.created[0]
    assert host == "10.0.0.11"
    assert body["attackCmd"] == attack_command("containerd", "stop", body["uid"], 90)
    assert body["recoverCmd"] == recover_command("containerd", "stop", body["uid"])
    ((action, sent_before),) = actions
    assert sent_before == 0
    assert action.kind == "recover-chaosd"
    assert "systemctl start containerd.service" in action.manual
    result = engine.restore(exp, before)
    assert result.ok, result.detail
    assert chaosd.recovered == [("10.0.0.11", body["uid"])]


def test_an_attack_chaosd_marked_failed_needs_no_recovery(valid_yaml: str) -> None:
    chaosd = FakeChaosd(fail_create=True, recover_attack_failed=True)
    engine = _engine(_cluster(), chaosd)
    exp = _experiment(valid_yaml, OUTAGE)
    before = engine.snapshot(exp)
    with pytest.raises(EngineError):
        engine.inject(exp)

    result = engine.restore(exp, before)

    assert result.ok, result.detail
    assert result.manual_actions == []


def test_the_kill_switch_stops_an_outage_before_the_next_node(valid_yaml: str) -> None:
    class Stop(Exception):
        pass

    label = {f"{api_group()}/chaos": "allowed"}
    api = FakeNodeCoreApi(
        nodes=[
            make_node("worker-1", internal_ip="10.0.0.11", labels=label),
            make_node("worker-2", internal_ip="10.0.0.12", labels=label),
            make_node("worker-3", internal_ip="10.0.0.13"),
        ],
        pods=[make_node_pod("demo-a", "worker-3")],
    )
    data = yaml.safe_load(valid_yaml)
    data.update(fault=OUTAGE, nodes={"names": ["worker-1", "worker-2"]}, duration="60s")
    data["restore"] = {"timeoutSeconds": 30}
    exp = parse_experiment(yaml.safe_dump(data))
    chaosd = FakeChaosd()
    clock = FakeClock()
    engine = NodeEngine(
        api,
        tool_config=ToolConfig(
            allowed_contexts=[CONTEXT], chaosd=MTLS, node_faults=NodeFaultConfig(max_nodes=2)
        ),
        context=CONTEXT,
        runner=OUTSIDE,
        chaosd=chaosd,
        sleep=clock.sleep,
        clock=clock,
    )

    def check() -> None:
        if chaosd.created:
            raise Stop

    engine.set_stop_check(check)
    before = engine.snapshot(exp)
    with pytest.raises(Stop):
        engine.inject(exp)

    assert [host for host, _ in chaosd.created] == ["10.0.0.11"]
    engine.set_stop_check(None)
    assert engine.restore(exp, before).ok
    assert [host for host, _ in chaosd.recovered] == ["10.0.0.11"]


def test_undoer_accepts_a_failed_runtime_attack_but_not_a_failed_stress() -> None:
    chaosd = FakeChaosd(recover_attack_failed=True)
    params = {"host": "10.0.0.11", "uid": UID, "node": "worker-1"}
    action = UndoAction(kind="recover-chaosd", label="r", manual="", params=params)
    with pytest.raises(ChaosdAttackFailedError):
        chaosd_undoer(chaosd)(action)
    runtime = action.model_copy(update={"params": {**params, "runtime": "containerd"}})
    assert chaosd_undoer(chaosd)(runtime)[0] == "already-undone"


# --- what runs on the node --------------------------------------------------


def _bash(tmp_path: Path, script: str, *, failing: str = "") -> tuple[int, list[str]]:
    """Run a node script for real, with systemd's commands replaced by recorders."""
    log = tmp_path / "log"
    log.write_text("", encoding="utf-8")
    for tool in ("systemctl", "systemd-run"):
        stub = tmp_path / tool
        stub.write_text(
            f'#!/bin/sh\necho "{tool} $*" >> {log}\n'
            f'case "{tool} $1" in "{failing}"*) [ -n "{failing}" ] && exit 1;; esac\nexit 0\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    done = subprocess.run(["bash", "-c", script], env=env, check=False)  # noqa: S603, S607
    return done.returncode, log.read_text(encoding="utf-8").splitlines()


def _index(lines: list[str], fragment: str) -> int:
    return next(i for i, line in enumerate(lines) if fragment in line)


@pytest.mark.parametrize(("runtime", "unit"), [("containerd", "containerd"), ("cri-o", "crio")])
def test_restart_timer_is_armed_before_the_runtime_stops(
    tmp_path: Path, runtime: str, unit: str
) -> None:
    code, lines = _bash(tmp_path, attack_command(runtime, "stop", UID, 90))
    assert code == 0
    armed = _index(lines, "--on-active=90s")
    assert f"tremor-runtime-{UID}" in lines[armed]
    assert f"systemctl start {unit}.service kubelet.service" in lines[armed]
    assert armed < _index(lines, f"systemctl stop {unit}.service")


@pytest.mark.parametrize("failing", ["systemctl is-active", "systemd-run"])
def test_nothing_stops_unless_it_can_be_brought_back(tmp_path: Path, failing: str) -> None:
    code, lines = _bash(tmp_path, attack_command("containerd", "stop", UID, 90), failing=failing)
    assert code != 0
    assert not any(line.startswith("systemctl stop") for line in lines)


def test_freeze_is_thawed_by_the_timer_and_by_recover(tmp_path: Path) -> None:
    code, lines = _bash(tmp_path, attack_command("containerd", "freeze", UID, 90))
    assert code == 0
    armed = _index(lines, "--on-active=90s")
    assert "SIGCONT" in lines[armed]
    assert armed < _index(lines, "--signal=SIGSTOP containerd.service")
    code, lines = _bash(tmp_path, recover_command("containerd", "freeze", UID))
    assert code == 0
    assert _index(lines, "SIGCONT") < _index(lines, "systemctl start containerd.service")


def test_recover_starts_the_runtime_then_disarms_the_timer(tmp_path: Path) -> None:
    code, lines = _bash(tmp_path, recover_command("containerd", "stop", UID))
    assert code == 0
    assert _index(lines, "systemctl start containerd.service") < _index(
        lines, f"systemctl stop tremor-runtime-{UID}.timer"
    )


def test_failed_start_fails_recover_and_keeps_the_timer(tmp_path: Path) -> None:
    code, lines = _bash(
        tmp_path, recover_command("containerd", "stop", UID), failing="systemctl start"
    )
    assert code != 0
    assert not any(".timer" in line for line in lines)
