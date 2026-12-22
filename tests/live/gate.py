"""The opt-in gate for the live platform and vendor suites.

A suite runs only when ``TREMOR_LIVE_SUITES`` names it, so an exported credential or
kubeconfig is never enough on its own. Naming a suite accepts what it costs. There is
no way to name them all at once, and none of them runs in CI, whatever is set there.
A suite that is named but not fully configured fails rather than skips, so a run that
checked nothing cannot be mistaken for one that passed.

The live GitHub suite is older and has its own gate in ``github_live.py``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

SUITES_VAR = "TREMOR_LIVE_SUITES"
REGION_VAR = "TREMOR_LIVE_AWS_REGION"


class LiveConfigError(RuntimeError):
    """The live suite was asked to run somewhere it must not, or without its settings."""


@dataclass(frozen=True)
class Suite:
    name: str
    marker: str
    #: What a run costs or changes, in words. Shown in the skip reason.
    cost: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()


def _platform(name: str) -> Suite:
    prefix = f"TREMOR_LIVE_{name.upper()}"
    return Suite(
        name=name,
        marker=f"live_{name}",
        cost="runs small pods on your cluster, and cordons and drains a node if you name one",
        required=(f"{prefix}_CONTEXT",),
        optional=(f"{prefix}_NODE",),
    )


SUITES: dict[str, Suite] = {
    suite.name: suite
    for suite in (
        _platform("eks"),
        _platform("gke"),
        _platform("aks"),
        _platform("openshift"),
        Suite(
            name="aws-vm",
            marker="live_aws_vm",
            cost="stops and starts one EC2 instance",
            required=(REGION_VAR, "TREMOR_LIVE_AWS_VM_INSTANCE"),
            optional=("TREMOR_LIVE_AWS_VM_CONTEXT",),
        ),
        Suite(
            name="fis",
            marker="live_fis",
            cost="starts an AWS FIS experiment, which AWS bills per action-minute",
            required=(REGION_VAR, "TREMOR_LIVE_FIS_TEMPLATE", "TREMOR_LIVE_FIS_QUEUE_URL"),
            optional=("TREMOR_LIVE_FIS_ROLE_ARN",),
        ),
        Suite(
            name="chaosd",
            marker="live_chaosd",
            cost="loads one node's CPU and memory for about two minutes",
            required=(
                "TREMOR_LIVE_CHAOSD_CONTEXT",
                "TREMOR_LIVE_CHAOSD_NODE",
                "TREMOR_LIVE_CHAOSD_CONFIG",
            ),
        ),
        Suite(
            name="komodor",
            marker="live_komodor",
            cost="posts one custom event to your Komodor account",
            required=("TREMOR_LIVE_KOMODOR_URL", "TREMOR_KOMODOR_API_KEY"),
        ),
    )
}


def _named(env: Mapping[str, str]) -> set[str]:
    names = {n.strip() for n in env.get(SUITES_VAR, "").split(",") if n.strip()}
    unknown = sorted(names - set(SUITES))
    if unknown:
        raise LiveConfigError(
            f"{SUITES_VAR} has unknown suites {', '.join(unknown)}; choose from "
            f"{', '.join(SUITES)}"
        )
    return names


def _in_ci(env: Mapping[str, str]) -> bool:
    return any(env.get(v, "").strip().lower() in {"true", "1"} for v in ("GITHUB_ACTIONS", "CI"))


def skip_reason(env: Mapping[str, str], name: str) -> str | None:
    """Why the suite must not run here, or None if it may."""
    suite = SUITES[name]
    if _in_ci(env):
        return "live platform and vendor suites never run in CI"
    if name not in _named(env):
        return f"add {name} to {SUITES_VAR} to run it: it {suite.cost}"
    return None


def settings(env: Mapping[str, str], name: str) -> dict[str, str]:
    """The suite's settings from the environment. Raises if a required one is missing."""
    suite = SUITES[name]
    values = {
        var: env[var].strip() for var in suite.required + suite.optional if env.get(var, "").strip()
    }
    missing = [var for var in suite.required if var not in values]
    if missing:
        raise LiveConfigError(f"the {name} suite also needs {', '.join(missing)}")
    return values
