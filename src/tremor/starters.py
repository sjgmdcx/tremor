"""``tremor init``: starter experiments for one workload, as Experiment resources.

A workload type picks the experiments worth starting with:

- ``web``: a Deployment that answers HTTP requests.
- ``worker``: a Deployment that takes work from a queue or a schedule.
- ``stateful``: a StatefulSet, such as a database or a broker.

The engine narrows them down. Workload faults need Tremor's own engine and faults inside a
pod need Chaos Mesh, so every file written for an engine can run on it.

The files are text, not a dump of the model, so that their comments say what to change.
Each is loaded again before any is written.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from tremor.engines.base import NATIVE_ENGINE
from tremor.resources import EXPERIMENT_KIND, api_version, label_prefix
from tremor.schema import MAX_PODS_CEILING, DnsLabel, ObjectName, parse_experiment, probe_host
from tremor.toolconfig import ToolConfig, ToolConfigError, load_tool_config

WorkloadType = Literal["web", "worker", "stateful"]
WORKLOAD_TYPES: tuple[WorkloadType, ...] = ("web", "worker", "stateful")
DEFAULT_DIR = "experiments"
#: Where the docs install the runner. It reads Experiments from its own namespace only.
DEFAULT_RUNNER_NAMESPACE = "tremor-system"

EXIT_OK = 0
EXIT_USAGE = 2


class Target(BaseModel):
    """The workload, as given on the command line."""

    model_config = ConfigDict(frozen=True)

    type: WorkloadType
    name: ObjectName
    namespace: DnsLabel
    replicas: int = Field(ge=2)
    url: str | None = None
    container: DnsLabel | None = None
    runner_namespace: DnsLabel
    engine: Literal["kubernetes", "chaos-mesh"]

    @field_validator("replicas", mode="before")
    @classmethod
    def _enough_replicas(cls, value: int) -> int:
        if value < 2:
            raise ValueError("must be at least 2: with one replica, losing a pod is an outage")
        return value

    @field_validator("url")
    @classmethod
    def _callable(cls, value: str | None) -> str | None:
        if value is not None:
            probe_host(value)
        return value

    @model_validator(mode="after")
    def _web_answers(self) -> Target:
        if self.type == "web" and self.url is None:
            raise ValueError("a web workload needs --url, the address its users or callers reach")
        return self

    @property
    def kind(self) -> str:
        return "StatefulSet" if self.type == "stateful" else "Deployment"

    @property
    def restore_seconds(self) -> int:
        return 300 if self.type == "stateful" else 120


@dataclass(frozen=True)
class Starter:
    """One experiment. The text fields may span lines."""

    about: str
    description: str
    hypothesis: str
    #: Lines of the ``fault`` and ``blastRadius`` blocks, without their indent.
    fault: str
    radius: str
    #: Fewest replicas that must stay available.
    at_least: int
    #: The Helm values under ``faults`` that let a run Job inject it.
    chart_fault: str


class LeftOut(Exception):
    """The experiment could not run on this workload."""


def scalar(value: str) -> str:
    """A string as YAML, quoted if it would otherwise read as something else."""
    text: str = yaml.safe_dump(value, width=float("inf"), allow_unicode=True)
    return text.removesuffix("\n").removesuffix("\n...")


def _indent(text: str, by: int) -> str:
    return "".join(f"{' ' * by}{line}\n" if line else "\n" for line in text.splitlines())


def _service(t: Target) -> str:
    return f"{t.name} still answers" if t.url else f"the rest of {t.name} stays available"


def loses_a_pod(t: Target) -> Starter:
    if t.type == "stateful":
        about = (
            "One pod is deleted, as in a node drain or an eviction. Its replacement has to\n"
            "attach the same volume, start and rejoin its peers."
        )
        fault = (
            "type: pod-delete\n"
            "# Match the pods' terminationGracePeriodSeconds. Never 0 on a StatefulSet: the\n"
            "# replacement could start while the old pod still writes to its volume.\n"
            "gracePeriodSeconds: 30"
        )
    else:
        about = "One pod disappears without warning, as when it crashes or its node dies."
        if t.type == "worker":
            about += "\nWhatever it was working on has to be picked up again."
        fault = "type: pod-delete\ngracePeriodSeconds: 0  # no time to finish cleanly"
    return Starter(
        about=about,
        description=f"Delete one pod of {t.name}.",
        hypothesis=f"With one pod gone, {_service(t)}, and the pod is replaced in time.",
        fault=fault,
        radius="maxPods: 1",
        at_least=t.replicas - 1,
        chart_fault="podDelete" if t.engine == "kubernetes" else "podDeleteChaosMesh",
    )


def _loses_half(t: Target) -> Starter:
    half = t.replicas // 2
    if half < 2:
        raise LeftOut(f"half of {t.replicas} replicas is one pod, as in loses-a-pod")
    if half > MAX_PODS_CEILING:
        raise LeftOut(f"half of {t.replicas} replicas is over the limit of {MAX_PODS_CEILING} pods")
    return Starter(
        about=(
            "Half the pods disappear at once, as when a zone is lost. The rest have to carry\n"
            "the load. Run loses-a-pod first.\n"
            "A PodDisruptionBudget that allows fewer than this many pods refuses the run. To\n"
            "test past it on purpose, add podDisruptionBudgets: ignore to blastRadius."
        ),
        description=f"Delete half the pods of {t.name} at once.",
        hypothesis=f"With half the pods gone, {_service(t)}, and they are replaced in time.",
        fault="type: pod-delete\ngracePeriodSeconds: 0",
        radius=(
            "percent: 50  # rounded down\n"
            f"maxPods: {half}  # refuse if {t.name} has grown and half is more than this"
        ),
        at_least=t.replicas - half,
        chart_fault="podDelete" if t.engine == "kubernetes" else "podDeleteChaosMesh",
    )


def _restarts(t: Target) -> Starter:
    if t.replicas > MAX_PODS_CEILING:
        raise LeftOut(
            f"a restart replaces all {t.replicas} pods, over the limit of {MAX_PODS_CEILING}"
        )
    # The default strategies: a quarter of a Deployment rounded down, one StatefulSet pod.
    down = 1 if t.type == "stateful" else max(1, t.replicas // 4)
    return Starter(
        about=(
            "Every pod is replaced at the workload's own rollout pace, as in each release. A\n"
            "restart that has not finished within restore.timeoutSeconds is rolled back and\n"
            "refutes the hypothesis."
        ),
        description=f"Restart the rollout of {t.name}.",
        hypothesis=f"While every pod is replaced, {_service(t)}, and the rollout finishes in time.",
        fault=(f"type: rollout-restart\nworkload:\n  kind: {t.kind}\n  name: {scalar(t.name)}"),
        radius=f"maxPods: {t.replicas}  # a restart replaces every pod",
        at_least=t.replicas - down,
        chart_fault="rolloutRestart",
    )


def _slow_pod(t: Target) -> Starter:
    return Starter(
        about=(
            "One pod answers slowly but stays ready, so it keeps getting traffic. Callers need\n"
            "timeouts and retries to cope. Raise latency towards the timeout you rely on."
        ),
        description=f"Delay everything one pod of {t.name} sends.",
        hypothesis=f"With one pod slow, {_service(t)} within the probe's timeout.",
        fault="type: network-latency\nlatency: 200ms\njitter: 50ms",
        radius="maxPods: 1",
        at_least=t.replicas - 1,
        chart_fault="network",
    )


def _cut_off(t: Target) -> Starter:
    if t.type == "stateful":
        about = (
            "One pod can reach nothing and nothing can reach it, though it keeps running. Its\n"
            "peers have to carry on without it, elect a new leader if it led, and take it back."
        )
    else:
        about = (
            "One pod can reach nothing, though it keeps running. Work it holds has to time out\n"
            "and go to another pod."
        )
    return Starter(
        about=about,
        description=f"Cut one pod of {t.name} off the network.",
        hypothesis=f"With one pod cut off, {_service(t)}, and the pod recovers by itself.",
        fault="type: network-partition",
        radius="maxPods: 1",
        at_least=t.replicas - 1,
        chart_fault="network",
    )


def _busy_cpu(t: Target) -> Starter:
    container = (
        f"container: {scalar(t.container)}"
        if t.container
        else "# container: NAME  # needed if the pods have more than one, sidecars included"
    )
    return Starter(
        about=(
            "One pod is short of CPU, as beside a noisy neighbour. The load counts against the\n"
            "container's own CPU limit. Set workers to that limit, in whole cores."
        ),
        description=f"Keep one core busy inside one pod of {t.name}.",
        hypothesis=f"With one pod short of CPU, {_service(t)}.",
        fault=f"type: pod-stress\nstressor: cpu\nworkers: 1\nload: 80\n{container}",
        radius="maxPods: 1",
        at_least=t.replicas - 1,
        chart_fault="podStress",
    )


Case = tuple[str, Callable[[Target], Starter]]
_LOSES_A_POD: Case = ("loses-a-pod", loses_a_pod)
_LOSES_HALF: Case = ("loses-half-its-pods", _loses_half)
_RESTARTS: Case = ("restarts", _restarts)
_SLOW_POD: Case = ("has-a-slow-pod", _slow_pod)
_CUT_OFF: Case = ("has-a-pod-cut-off", _cut_off)
_BUSY_CPU: Case = ("has-a-busy-cpu", _busy_cpu)

#: What each workload type starts with, by the engine that injects.
CATALOGUE: Mapping[str, Mapping[WorkloadType, tuple[Case, ...]]] = {
    "kubernetes": {
        "web": (_LOSES_A_POD, _LOSES_HALF, _RESTARTS),
        "worker": (_LOSES_A_POD, _LOSES_HALF, _RESTARTS),
        # Losing half a quorum is an outage by design, so it is not a starter.
        "stateful": (_LOSES_A_POD, _RESTARTS),
    },
    "chaos-mesh": {
        "web": (_LOSES_A_POD, _LOSES_HALF, _SLOW_POD, _BUSY_CPU),
        "worker": (_LOSES_A_POD, _LOSES_HALF, _CUT_OFF, _BUSY_CPU),
        "stateful": (_LOSES_A_POD, _CUT_OFF, _BUSY_CPU),
    },
}


def experiment_name(t: Target, case: str) -> str:
    """``<namespace>-<workload>-<case>``, shortened with a hash if it is not a DNS label.

    The namespace is in it because the runner keeps every Experiment in one namespace.
    """
    head, room = f"{t.namespace}-{t.name.replace('.', '-')}", 62 - len(case)
    if len(head) > room:
        digest = hashlib.sha256(f"{t.namespace}/{t.name}".encode()).hexdigest()[:6]
        head = f"{head[: room - 7].rstrip('-')}-{digest}"
    return f"{head}-{case}"


_NO_URL = """\
# These probes only see whether pods are up. Add one for the work itself, such as the
# depth of a queue or replication lag, with type: prometheus. Its host goes in allowedHosts."""


def render(t: Target, case: str, s: Starter) -> str:
    """The experiment as YAML with comments."""
    http = ""
    probes = ["enough-replicas"]
    if t.url is not None:
        probes.insert(0, "responds")
        http = f"""\
- name: responds
  type: http
  url: {scalar(t.url)}
  expectStatus: 200
  timeoutSeconds: 2
  toleratedFailures: 2  # a brief blip while endpoints update is not a refutation
"""
    hosts = f"allowedHosts:\n  - {scalar(probe_host(t.url))}\n" if t.url else ""
    aborts = "".join(f"- probe: {name}\n  consecutiveFailures: 3\n" for name in probes)
    return (
        "".join(f"# {line}\n" for line in s.about.splitlines())
        + f"""\
apiVersion: {api_version()}
kind: {EXPERIMENT_KIND}
metadata:
  name: {scalar(experiment_name(t, case))}
  namespace: {scalar(t.runner_namespace)}  # the runner's, not the target's
spec:
  description: {scalar(s.description)}
  hypothesis: >-
    {s.hypothesis}
  steadyState:
{_indent(hosts, 4)}    intervalSeconds: 2
{"" if t.url else _indent(_NO_URL, 4)}    probes:
{_indent(http, 6)}      - name: enough-replicas
        type: kubernetes
        check: available-replicas
        workload:
          kind: {t.kind}
          name: {scalar(t.name)}
        comparator: ">="
        threshold: {s.at_least}  # of {t.replicas}
  fault:
{_indent(s.fault, 4)}  blastRadius:
    namespace: {scalar(t.namespace)}
    workloadRef:
      kind: {t.kind}
      name: {scalar(t.name)}
{_indent(s.radius, 4)}  abortConditions:
{_indent(aborts, 4)}  duration: 1m
  restore:
    timeoutSeconds: {t.restore_seconds}  # how long the pods may take to be ready again
"""
    )


def _needs(t: Target, starters: Sequence[Starter]) -> str:
    """What the in-cluster runner has to be allowed before it can run them."""
    spaces = f"namespaces: [{json.dumps(t.namespace)}]"
    faults = "".join(
        f"  {name}:\n    {spaces}\n" for name in dict.fromkeys(s.chart_fault for s in starters)
    )
    text = (
        "For the in-cluster runner, add these to your Helm values:\n\n"
        f"faults:\n{faults}probes:\n  kubernetes:\n    {spaces}\n\n"
        "and label the namespace, in git if that is where it is managed:\n\n"
        f"kubectl label namespace {t.namespace} {label_prefix()}/chaos=allowed\n"
    )
    if t.engine == "chaos-mesh":
        text += "\nThe tool config needs engines.default: chaos-mesh.\n"
    if t.url is not None:
        parts = urlsplit(t.url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        text += (
            "\nRun Jobs call the URL, so networkPolicy.job.extraEgress must allow "
            f"{probe_host(t.url)} port {port}.\n"
        )
    return text


def plain_problems(exc: ValidationError) -> str:
    return "; ".join(
        ": ".join(
            [
                *("--" + str(part).replace("_", "-") for part in error["loc"][:1]),
                error["msg"].removeprefix("Value error, "),
            ]
        )
        for error in exc.errors()
    )


def default_engine(config: ToolConfig) -> str:
    """The engine the in-cluster runner uses for a fault that both can inject."""
    return config.runner.engine or config.engines.default or NATIVE_ENGINE


def _target(args: argparse.Namespace) -> Target:
    """Raises ValueError, whose text is for the user."""
    try:
        config = load_tool_config()
    except ToolConfigError as exc:
        raise ValueError(str(exc)) from exc
    try:
        target = Target(
            type=args.type,
            name=args.name,
            namespace=args.namespace,
            replicas=args.replicas,
            url=args.url,
            container=args.container,
            runner_namespace=args.runner_namespace,
            engine=args.engine or default_engine(config),
        )
    except ValidationError as exc:
        raise ValueError(plain_problems(exc)) from exc
    if target.namespace in config.all_protected_namespaces():
        raise ValueError(f"namespace {target.namespace!r} is protected and cannot be targeted")
    return target


def write_new(files: Mapping[Path, str]) -> bool:
    """Write every file, or none if one is already there. False if they were not written."""
    existing = [str(path) for path in files if path.exists()]
    if existing:
        print(
            f"nothing was written: {', '.join(existing)} already there. Delete what you want "
            "written again, or choose another --dir",
            file=sys.stderr,
        )
        return False
    for path, text in files.items():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        except OSError as exc:
            print(f"cannot write to {path.parent}: {exc}", file=sys.stderr)
            return False
        print(f"wrote {path}")
    return True


def cmd_init(args: argparse.Namespace) -> int:
    try:
        target = _target(args)
    except ValueError as exc:
        print(f"nothing was written: {exc}", file=sys.stderr)
        return EXIT_USAGE
    folder = Path(args.dir) / target.namespace / target.name
    files: dict[Path, str] = {}
    starters: list[Starter] = []
    left_out: list[str] = []
    for case, build in CATALOGUE[target.engine][target.type]:
        try:
            starter = build(target)
        except LeftOut as exc:
            left_out.append(f"left out {case}: {exc}")
            continue
        text = render(target, case, starter)
        parse_experiment(text)  # a file that does not load is a bug here, not the user's
        files[folder / f"{case}.yaml"] = text
        starters.append(starter)
    if not write_new(files):
        return EXIT_USAGE
    for line in left_out:
        print(line)
    print(f"\n{_needs(target, starters)}")
    print(
        "Read each file and set its limits, then commit them. Nothing runs until someone "
        "approves it."
    )
    return EXIT_OK


def add_parser(sub: Any) -> None:
    init = sub.add_parser(
        "init",
        help="write starter experiments for a workload, as resources for GitOps",
        description="Write starter experiments for one workload. Contacts no cluster.",
    )
    init.add_argument(
        "type",
        choices=WORKLOAD_TYPES,
        help="web: a Deployment that answers HTTP. worker: a Deployment that takes work from a "
        "queue. stateful: a StatefulSet",
    )
    init.add_argument("name", help="name of the Deployment or StatefulSet")
    init.add_argument("--namespace", required=True, help="namespace the workload is in")
    init.add_argument(
        "--replicas",
        required=True,
        type=int,
        help="how many replicas it runs, which sets how many must stay up",
    )
    init.add_argument(
        "--url",
        help="address to check during each fault, which must answer 200. Required for web",
    )
    init.add_argument("--container", help="container to stress, if the pods have more than one")
    init.add_argument(
        "--engine",
        choices=tuple(CATALOGUE),
        help="write experiments this engine can run (default: engines.default in the tool "
        "config, else kubernetes)",
    )
    init.add_argument("--dir", default=DEFAULT_DIR, help="default: %(default)s")
    init.add_argument(
        "--runner-namespace",
        default=DEFAULT_RUNNER_NAMESPACE,
        help="namespace the in-cluster runner is in, where Experiments go (default: %(default)s)",
    )
    init.set_defaults(func=cmd_init)
