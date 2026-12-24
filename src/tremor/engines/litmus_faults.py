"""Tremor's faults as LitmusChaos experiments and their settings.

Litmus names a ready-made experiment and tunes it with environment variables. Three facts
from its source (3.33) shape the mapping:

- A variable left out takes the default of the ``ChaosExperiment`` installed in the cluster,
  which somebody may have changed. Every variable that widens or narrows the fault is
  therefore set, if only to nothing. How Litmus reaches the node (container runtime, socket,
  images, network interface) is its operator's business and is never set.
- Its network experiments shape packets as they leave the pod, with ``tc``. A packet sent to
  a Service still carries the Service's address then, so a fault with peer pods is applied
  at both ends, where the peer's replies do match.
- It can only drop what a pod sends, so it cannot cut a pod off in both directions. Its
  ``pod-network-partition`` writes a NetworkPolicy, which some CNIs ignore and any other
  policy that allows the traffic defeats.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from tremor.engines.base import EngineError
from tremor.engines.chaos_mesh_network import token_bucket
from tremor.engines.pod_checks import network_peer
from tremor.schema import (
    ContainerKillFault,
    Experiment,
    NetworkBandwidthFault,
    NetworkLatencyFault,
    NetworkLossFault,
    PodStressFault,
)

_MIB = 1024 * 1024
#: What every experiment is told: hit the pods it was given, all at once, straight away.
_ALWAYS = {
    "TARGET_PODS": "",
    "PODS_AFFECTED_PERC": "",
    "NODE_LABEL": "",
    "RAMP_TIME": "",
    "SEQUENCE": "parallel",
}
_ALL_TRAFFIC = {
    "TARGET_CONTAINER": "",
    "DESTINATION_IPS": "",
    "DESTINATION_HOSTS": "",
    "SOURCE_PORTS": "",
    "DESTINATION_PORTS": "",
    "CORRELATION": "0",
}


@dataclass(frozen=True)
class LitmusFault:
    """One of Litmus's experiments, and the settings that make it Tremor's fault."""

    experiment: str
    env: Mapping[str, str]


def litmus_fault(experiment: Experiment, *, container: str | None, seconds: int) -> LitmusFault:
    """``seconds`` is when Litmus ends a lasting fault by itself.

    Raises :class:`EngineError` for a fault Litmus has no equal of. Needs no cluster.
    """
    fault = experiment.fault
    if isinstance(fault, ContainerKillFault):
        # Litmus kills, waits for the interval, and stops once the duration has passed: once.
        name = "container-kill"
        own = {
            "SIGNAL": "SIGKILL",
            "CHAOS_INTERVAL": "1",
            "INTER_POD_KILL_INTERVAL_SECONDS": "0",
        }
        seconds = 1
    elif isinstance(fault, PodStressFault) and fault.stressor == "cpu":
        name = "pod-cpu-hog"
        own = {"CPU_CORES": str(fault.workers), "CPU_LOAD": str(fault.load)}
    elif isinstance(fault, PodStressFault):
        if fault.size_bytes % _MIB:
            raise EngineError(
                f"the litmus engine takes fault.size in whole MiB, and {fault.size} is not"
            )
        # stress-ng divides it between the workers, so it is the total, as in the schema.
        name = "pod-memory-hog"
        own = {
            "MEMORY_CONSUMPTION": str(fault.size_bytes // _MIB),
            "NUMBER_OF_WORKERS": str(fault.workers),
        }
    elif isinstance(fault, NetworkLatencyFault):
        name = "pod-network-latency"
        own = {
            **_ALL_TRAFFIC,
            "NETWORK_LATENCY": str(fault.latency_ms),
            "JITTER": str(fault.jitter_ms),
        }
    elif isinstance(fault, NetworkLossFault):
        name = "pod-network-loss"
        own = {**_ALL_TRAFFIC, "NETWORK_PACKET_LOSS_PERCENTAGE": f"{fault.percent:.12g}"}
    elif isinstance(fault, NetworkBandwidthFault):
        burst, limit = token_bucket(fault)
        name = "pod-network-rate-limit"
        own = {
            **_ALL_TRAFFIC,
            "NETWORK_BANDWIDTH": fault.rate,
            "BURST": str(burst),
            "LIMIT": str(limit),
            "PEAK_RATE": "",
            "MIN_BURST": "",
        }
    else:
        raise EngineError(f"the litmus engine cannot run {fault.type}")
    if container is not None:
        own["TARGET_CONTAINER"] = container
    return LitmusFault(name, {**_ALWAYS, **own, "TOTAL_CHAOS_DURATION": str(seconds)})


def destinations(addresses: Iterable[str]) -> str:
    """Addresses, ranges and ``address:port`` pairs as Litmus's ``DESTINATION_IPS``.

    Raises :class:`EngineError` for one its filters would silently not match.
    """
    return ",".join(_destination(address) for address in addresses)


def _destination(address: str) -> str:
    host, colon, port = address.partition(":")
    try:
        ipaddress.IPv4Network(host)
    except ValueError:
        raise EngineError(
            f"the litmus engine can match only IPv4 addresses, not {address}"
        ) from None
    return f"{host}|{port}" if colon else host


def check_supported(experiment: Experiment) -> None:
    """Raises :class:`EngineError` for what Litmus cannot do as written. Needs no cluster."""
    litmus_fault(experiment, container=None, seconds=0)
    peer = network_peer(experiment)
    if peer is not None:
        destinations(peer.cidrs or [])
