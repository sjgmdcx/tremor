"""Network faults as Chaos Mesh ``NetworkChaos`` specs.

Chaos Mesh applies these inside each pod's own network namespace, with tc, ipset and
iptables, so they work the same whatever CNI the cluster runs.

Two facts about that shape the mapping:

- Linux shapes packets as they leave. Latency, loss and bandwidth with no peer, or with
  an address range as the peer, therefore apply to what the target pods send.
- A packet sent to a Service still carries the Service's address when it leaves the pod,
  so it does not match a rule for the peer pods. Faults with peer pods are applied at
  both ends, where the peer's replies do match. One end alone could silently do nothing.
"""

from __future__ import annotations

from typing import Any

from tremor.schema import (
    NetworkBandwidthFault,
    NetworkFault,
    NetworkLatencyFault,
    NetworkLossFault,
)

#: Smallest token bucket, in bytes: a few full-size packets.
_MIN_BUFFER_BYTES = 10_000
#: A bucket must hold at least one kernel timer tick of traffic (100 Hz at worst), or the
#: real rate falls short of the one asked for.
_TICKS_PER_SECOND = 100
#: How much traffic may queue before packets are dropped, as time at the given rate.
_QUEUE_MILLISECONDS = 400


def token_bucket(fault: NetworkBandwidthFault) -> tuple[int, int]:
    """The burst and the limit of the kernel's token bucket for this rate, in bytes."""
    per_second = fault.rate_bits // 8
    burst = max(_MIN_BUFFER_BYTES, per_second // _TICKS_PER_SECOND)
    return burst, burst + per_second * _QUEUE_MILLISECONDS // 1000


def _bandwidth(fault: NetworkBandwidthFault) -> dict[str, Any]:
    buffer, limit = token_bucket(fault)
    return {"rate": fault.rate, "buffer": buffer, "limit": limit}


def network_spec(fault: NetworkFault) -> dict[str, Any]:
    """The action, its settings and the direction. The caller adds selectors and peers."""
    if isinstance(fault, NetworkLatencyFault):
        delay = {"latency": fault.latency}
        if fault.jitter is not None:
            delay["jitter"] = fault.jitter
        spec: dict[str, Any] = {"action": "delay", "delay": delay}
    elif isinstance(fault, NetworkLossFault):
        spec = {"action": "loss", "loss": {"loss": f"{fault.percent:.12g}"}}
    elif isinstance(fault, NetworkBandwidthFault):
        spec = {"action": "bandwidth", "bandwidth": _bandwidth(fault)}
    else:
        return {"action": "partition", "direction": "both"}
    peer_pods = fault.peer is not None and fault.peer.label_selector is not None
    return {**spec, "direction": "both" if peer_pods else "to"}
