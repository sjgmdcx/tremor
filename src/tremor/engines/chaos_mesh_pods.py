"""Pod stress as a Chaos Mesh ``StressChaos`` spec.

With no container named, ``StressChaos`` stresses the pod's first one. An injected sidecar
can be first, so Tremor always names the container (see :mod:`tremor.engines.pod_checks`).
"""

from __future__ import annotations

from typing import Any

from tremor.schema import PodStressFault


def stressors(fault: PodStressFault) -> dict[str, Any]:
    """The ``stressors`` block of a ``StressChaos``."""
    if fault.stressor == "cpu":
        return {"cpu": {"workers": fault.workers, "load": fault.load}}
    # Chaos Mesh divides size between the workers, so it is the total, as in the schema.
    return {"memory": {"workers": fault.workers, "size": fault.size}}
