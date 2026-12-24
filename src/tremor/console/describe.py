"""An experiment, its fault and where its result went, in words.

The run list, the pages and the PDF all take their wording from here. Everything is read
from the stored record. A fault this console does not know is named and not described.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import yaml
from pydantic import TypeAdapter, ValidationError

from tremor.schedule import random_times_text
from tremor.schema import (
    HTTP_FAULT_TYPES,
    MAX_PODS_CEILING,
    TCP_FAULT_TYPES,
    Fault,
)

_FAULT: TypeAdapter[Any] = TypeAdapter(Fault)
_PLATFORMS = {"incident_io": "incident.io", "pagerduty": "PagerDuty", "komodor": "Komodor"}
_FORMATS = {"json": "JSON", "cloudevents": "CloudEvents"}


class RecordError(ValueError):
    """The stored record is not one this console can show."""


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}" + ("" if count == 1 else "s")


def _workload(fault: dict[str, Any]) -> str:
    return f"{str(fault['workload']['kind']).lower()}/{fault['workload']['name']}"


def _stress(fault: dict[str, Any]) -> str:
    if fault["stressor"] == "memory":
        return f"{fault['size']} of memory held"
    return f"{fault['load']}% load on {plural(fault['workers'], 'CPU worker')}"


def _outage(fault: dict[str, Any]) -> str:
    return f"{fault['runtime']} {'frozen' if fault.get('mode') == 'freeze' else 'stopped'}"


_EFFECTS: dict[str, Callable[[dict[str, Any]], str]] = {
    "host-stress": _stress,
    "runtime-outage": _outage,
    "scale-down": lambda f: f"{_workload(f)} down to {plural(f['replicas'], 'replica')}",
    "rollout-restart": lambda f: f"every pod of {_workload(f)}",
    "control-plane-stop": lambda f: f"{f['component']} stopped",
}


def effect(experiment: dict[str, Any]) -> str | None:
    """What the fault does, beyond its type. None if the type says it all."""
    fault = experiment["fault"]
    if fault["type"] in _EFFECTS:
        return _EFFECTS[fault["type"]](fault)
    try:
        known = _FAULT.validate_python(fault)
    except ValidationError:
        return None
    summary = getattr(known, "summary", None)
    return str(summary()) if summary is not None else None


def _traffic(experiment: dict[str, Any]) -> str | None:
    """Which requests or connections a fault in a proxy hits. None for any other fault."""
    fault = experiment["fault"]
    if fault["type"] in TCP_FAULT_TYPES:
        proxy = fault["proxy"]
        return f"{fault['percent']:g}% of connections through {proxy['service']}/{proxy['name']}"
    if fault["type"] not in HTTP_FAULT_TYPES:
        return None
    route = fault.get("route")
    ref = (
        f"{str(route['kind']).lower()}/{route['name']}" if route else f"service/{fault['service']}"
    )
    return f"{fault['percent']:g}% of requests to {ref}"


def _peers(experiment: dict[str, Any]) -> str | None:
    peer = experiment["fault"].get("peer") or {}
    if not peer.get("labelSelector"):
        return None
    most = peer.get("maxPods") or MAX_PODS_CEILING
    return f"{plural(most, 'peer pod')} matching {peer['labelSelector']}"


def _nodes(experiment: dict[str, Any]) -> list[str]:
    return list((experiment.get("nodes") or {}).get("names") or [])


def selector(experiment: dict[str, Any]) -> str:
    """Which pods, as briefly as the file says it."""
    radius = experiment["blastRadius"]
    workload = radius.get("workloadRef")
    if workload:
        text = f"{str(workload['kind']).lower()}/{workload['name']}"
    else:
        text = str(radius["labelSelector"])
    if radius.get("optInLabel"):
        text += f", if labelled {radius['optInLabel']}"
    spared = radius.get("excludeLabels")
    return f"{text}, except {' or '.join(spared)}" if spared else text


def _which(radius: dict[str, Any]) -> str:
    """Which pods, to follow the word "pods"."""
    workload = radius.get("workloadRef")
    if workload:
        which = f"of {str(workload['kind']).lower()}/{workload['name']}"
    else:
        which = f"matching {radius['labelSelector']}"
    opt_in = radius.get("optInLabel")
    return f"{which} and labelled {opt_in}" if opt_in else which


def _pods(radius: dict[str, Any]) -> str:
    most = plural(radius.get("maxPods", 1), "pod")
    if radius.get("percent"):
        which = f"{radius['percent']}% of the pods (at most {radius['maxPods']})"
    else:
        which = f"up to {most}"
    which += f" {_which(radius)}"
    spared = radius.get("excludeLabels")
    return f"{which}, except those labelled {' or '.join(spared)}," if spared else which


def limit(experiment: dict[str, Any]) -> str:
    """The most the experiment may touch."""
    if experiment["fault"]["type"] == "external":
        return f"set in {experiment['fault']['tool']}, not enforced by Tremor"
    nodes = _nodes(experiment)
    if nodes:
        return f"node{'' if len(nodes) == 1 else 's'} {', '.join(nodes)}"
    traffic = _traffic(experiment)
    if traffic:
        return traffic
    radius = experiment["blastRadius"]
    text = f"at most {plural(radius.get('maxPods', 1), 'pod')}"
    if radius.get("percent"):
        text = f"{radius['percent']}% of the pods, {text}"
    peers = _peers(experiment)
    return f"{text}, and at most {peers}" if peers else text


def schedule(experiment: dict[str, Any]) -> str | None:
    block = experiment.get("schedule")
    if not block:
        return None
    until = f", until {block['until']}" if block.get("until") else ""
    when = block.get("cron")
    times = block.get("random")
    if times:
        when = random_times_text(
            times["days"],
            times["start"],
            times["end"],
            times.get("oneDayIn", 1),
            times.get("runsPerDay", 1),
        )
    return f"{when}, {block.get('timeZone', 'UTC')}{until}"


def _head(experiment: dict[str, Any]) -> str:
    fault, radius = experiment["fault"], experiment["blastRadius"]
    kind, space = fault["type"], f"in namespace {radius['namespace']}"
    nodes = ", ".join(_nodes(experiment))
    pods = f"{_pods(radius)} {space}"
    if kind == "pod-delete":
        return f"Deletes {pods}"
    if kind == "node-cordon":
        return f"Cordons {nodes}"
    if kind == "node-drain":
        return f"Drains {nodes}"
    if kind == "node-stop":
        return f"Stops the machine behind {nodes}"
    if kind == "runtime-outage":
        verb = "Freezes" if fault.get("mode") == "freeze" else "Stops"
        return f"{verb} {fault['runtime']} on {nodes}"
    if kind == "scale-down":
        down = f"down to {plural(fault['replicas'], 'replica')}"
        return f"Scales {_workload(fault)} {space} {down}"
    if kind == "rollout-restart":
        return f"Restarts every pod of {_workload(fault)} {space}"
    if kind == "control-plane-stop":
        return f"Stops {fault['component']}"
    if kind == "external":
        aim = f"pods {_which(radius)} {space}"
        return (
            f"Watches while {fault['tool']} injects: {fault['description'].rstrip('.')}, "
            f"aimed at {aim}"
        )
    does = effect(experiment)
    if does is None:
        return f"{kind} on {nodes or pods}"
    if kind in HTTP_FAULT_TYPES:
        return f"{does} {space}"
    if kind in TCP_FAULT_TYPES:
        return f"{does[0].upper()}{does[1:]}, {space}"
    return f"{does[0].upper()}{does[1:]}, " + (f"on {nodes}" if nodes else f"for {pods}")


def plan(experiment: dict[str, Any]) -> dict[str, Any]:
    """What the experiment does when it runs, written from its fields."""
    steady = experiment.get("steadyState") or {}
    watches = experiment["fault"]["type"] == "external"
    lines = [f"{'Watches' if watches else 'Holds the fault'} for {experiment.get('duration')}s"]
    if steady.get("intervalSeconds"):
        lines[0] += f", checking probes every {steady['intervalSeconds']}s"
    lines[0] += "."
    peers = _peers(experiment)
    if peers:
        lines.append(f"Also touches up to {peers}.")
    if experiment["blastRadius"].get("podDisruptionBudgets") == "ignore":
        lines.append("Ignores PodDisruptionBudgets.")
    for condition in experiment.get("abortConditions") or []:
        failures = condition.get("consecutiveFailures", 1)
        verb = "Refutes" if watches else "Aborts"
        lines.append(
            f"{verb} if {condition['probe']} fails {plural(failures, 'check')}"
            + (" in a row." if failures > 1 else ".")
        )
    timeout = (experiment.get("restore") or {}).get("timeoutSeconds")
    if timeout and not watches:
        lines.append(f"Waits up to {timeout}s for the blast radius to be restored.")
    repeats = schedule(experiment)
    if repeats:
        lines.append(f"Runs on a schedule: {repeats}.")
    return {"head": f"{_head(experiment)}.", "lines": lines}


def deliveries(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Each tool the result was sent to, and whether it got there."""
    found = []
    sink = record.get("sink")
    if sink:
        found.append(("Webhook", _FORMATS.get(sink["format"], sink["format"]), sink))
    for sent in record.get("platformSinks") or []:
        what = f"{str(sent['kind']).replace('_', ' ')}, {sent['action']}"
        found.append((_PLATFORMS.get(sent["platform"], sent["platform"]), what, sent))
    return [
        {"to": to, "what": what, "delivered": bool(sent["delivered"]), "text": _arrived(sent)}
        for to, what, sent in found
    ]


def _arrived(sent: dict[str, Any]) -> str:
    if sent["delivered"]:
        return "Delivered"
    status = f", HTTP {sent['httpStatus']}" if sent.get("httpStatus") else ""
    return f"Not delivered after {plural(sent['attempts'], 'attempt')}{status}"


def _set_only(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _set_only(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_set_only(v) for v in value]
    return value


def as_yaml(experiment: dict[str, Any]) -> str:
    """The experiment as the record holds it, without the fields nobody set."""
    text: str = yaml.safe_dump(_set_only(experiment), sort_keys=False, allow_unicode=True, width=88)
    return text
