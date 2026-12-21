"""The shell commands a runtime outage runs on a node, through chaosd.

chaosd runs these as root on the host, so they are built only from the fixed
choices below and an attack uid that Tremor generated. Nothing from an experiment
file is interpolated.

The runtime must come back even if Tremor, the network and the cluster all fail,
and no pod on the node can be relied on to do it. So the node arms its own systemd
timer first, and only then takes the runtime down. If the timer cannot be armed,
nothing is stopped. Tremor's recover brings the runtime back sooner and disarms
the timer; the timer is the backstop.
"""

from __future__ import annotations

from typing import Literal

Runtime = Literal["containerd", "cri-o"]
Mode = Literal["stop", "freeze"]

#: The systemd unit of each runtime.
UNITS: dict[str, str] = {"containerd": "containerd.service", "cri-o": "crio.service"}
#: Started again with the runtime, in case stopping it took the kubelet down too.
KUBELET_UNIT = "kubelet.service"
#: How long after the fault window the node's own timer brings the runtime back.
RESTART_MARGIN_SECONDS = 30


def timer_unit(uid: str) -> str:
    return f"tremor-runtime-{uid}"


def _thaw(unit: str) -> str:
    # systemd's watchdog may already have replaced a frozen runtime, so this may fail.
    return f"systemctl kill --kill-who=main --signal=SIGCONT {unit} || true"


def _start(unit: str) -> str:
    return f"systemctl start {unit} {KUBELET_UNIT}"


def attack_command(runtime: str, mode: str, uid: str, restart_after: int) -> str:
    """Arm the restart timer, then stop or freeze the runtime."""
    unit = UNITS[runtime]
    arm = (
        f"systemd-run --collect --unit={timer_unit(uid)} --on-active={restart_after}s "
        "--timer-property=AccuracySec=1s"
    )
    if mode == "freeze":
        arm += f" /bin/sh -c '{_thaw(unit)}; {_start(unit)}'"
        fault = f"systemctl kill --kill-who=main --signal=SIGSTOP {unit}"
    else:
        arm += f" {_start(unit)}"
        fault = f"systemctl stop {unit}"
    checks = [f"systemctl is-active --quiet {u}" for u in (unit, KUBELET_UNIT)]
    return "\n".join(["set -e", *checks, arm, fault])


def recover_command(runtime: str, mode: str, uid: str) -> str:
    """Bring the runtime back, then disarm the timer. Safe to repeat."""
    unit = UNITS[runtime]
    thaw = [_thaw(unit)] if mode == "freeze" else []
    disarm = f"systemctl stop {timer_unit(uid)}.timer 2>/dev/null || true"
    return "\n".join(["set -e", *thaw, _start(unit), disarm])


def manual_start(runtime: str) -> str:
    """What a person runs on the node if nothing else brought the runtime back."""
    return f"on the node: {_start(UNITS[runtime])}"
