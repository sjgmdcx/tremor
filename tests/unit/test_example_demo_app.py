"""The demo app the kind examples and the kind tests share."""

from __future__ import annotations

from pathlib import Path

import yaml

from tremor.schema import load_experiment

KIND = Path(__file__).parents[2] / "examples" / "kind"


def test_losing_the_fragile_pod_is_always_long_enough_for_a_probe_to_see() -> None:
    """A fast node replaces a pod in under a second, between two probes a second apart."""
    documents = yaml.safe_load_all((KIND / "demo-app.yaml").read_text(encoding="utf-8"))
    (fragile,) = [
        d for d in documents if (d["kind"], d["metadata"]["name"]) == ("Deployment", "fragile")
    ]
    (container,) = fragile["spec"]["template"]["spec"]["containers"]
    outage = container["readinessProbe"].get("initialDelaySeconds", 0)
    experiment = load_experiment(KIND / "fragile-pod-delete.tremor.yaml")
    assert outage >= 3 * experiment.steady_state.interval_seconds
