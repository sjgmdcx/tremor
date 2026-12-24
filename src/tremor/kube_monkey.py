"""``tremor kube-monkey``: turn kube-monkey's labels into experiments on a random schedule.

kube-monkey reads its labels each day and decides then what dies. Tremor reads them once, here,
and writes one Experiment for each workload, so that how much may be killed and when is
reviewed, approved and kept in git. What stays live is the opt-in: only pods that still have
kube-monkey's label are touched.

=================================  ==================================================
``kube-monkey/enabled: enabled``   the workload is converted
``kube-monkey/mtbf``, in days      ``schedule.random.oneDayIn``
``kube-monkey/kill-mode`` and      ``blastRadius.maxPods`` or ``percent``. Tremor hits a share
``kill-value``                     exactly, so ``random-max-percent`` becomes its upper limit
=================================  ==================================================

A workload that would lose every pod, or that says something this cannot express, is left
out and named. It reads manifests or the output of kubectl, and contacts no cluster.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from tremor.resources import label_prefix
from tremor.schedule import Schedule
from tremor.schema import MAX_PODS_CEILING, parse_experiment
from tremor.starters import (
    DEFAULT_DIR,
    DEFAULT_RUNNER_NAMESPACE,
    EXIT_OK,
    EXIT_USAGE,
    LeftOut,
    Starter,
    Target,
    default_engine,
    loses_a_pod,
    plain_problems,
    render,
    scalar,
    write_new,
)
from tremor.toolconfig import ToolConfig, ToolConfigError, load_tool_config

CASE = "loses-pods-at-random"
#: Some workloads were left out, so somebody has to look at them.
EXIT_LEFT_OUT = 1

_PREFIX = "kube-monkey/"
_ENABLED = {f"{_PREFIX}enabled": "enabled"}
_IDENTIFIER = f"{_PREFIX}identifier"
_KINDS = {"Deployment": "worker", "StatefulSet": "stateful", "DaemonSet": None}


def _objects(document: Any) -> Iterator[dict[str, Any]]:
    """The objects in one YAML document, looking inside lists. Raises ValueError."""
    if document is None:
        return
    if not isinstance(document, dict):
        raise ValueError("it does not hold Kubernetes manifests")
    if "items" in document:
        for item in document["items"] or []:
            yield from _objects(item)
    else:
        yield document


def _labels(obj: Any) -> dict[str, str]:
    metadata = obj.get("metadata") if isinstance(obj, dict) else None
    labels = metadata.get("labels") if isinstance(metadata, dict) else None
    return {str(k): str(v) for k, v in labels.items()} if isinstance(labels, dict) else {}


def _spec(obj: dict[str, Any]) -> dict[str, Any]:
    spec = obj.get("spec")
    return spec if isinstance(spec, dict) else {}


def _opted_in(obj: dict[str, Any]) -> bool:
    if obj.get("kind") not in _KINDS:
        return False
    # Older versions of kube-monkey read the pod template's labels, newer ones the workload's.
    return any(
        _ENABLED.items() <= _labels(place).items() for place in (obj, _spec(obj).get("template"))
    )


def _number(labels: dict[str, str], name: str, low: int, high: int) -> int:
    text = labels.get(_PREFIX + name, "")
    if not (text.isascii() and text.isdigit()) or not low <= int(text) <= high:
        raise LeftOut(f"{_PREFIX}{name} is {text!r}, not a whole number from {low} to {high}")
    return int(text)


def _opt_in_label(pods: dict[str, str]) -> str:
    """The kube-monkey label the pods themselves have."""
    if _ENABLED.items() <= pods.items():
        return f"{_PREFIX}enabled=enabled"
    if pods.get(_IDENTIFIER):
        return f"{_IDENTIFIER}={pods[_IDENTIFIER]}"
    raise LeftOut("it has no kube-monkey label on its pods, so none could opt in")


def _kills(labels: dict[str, str], replicas: int) -> tuple[int, int | None, str]:
    """How many pods to hit, the share that is, and what to say about it."""
    mode = labels.get(f"{_PREFIX}kill-mode", "")
    percent, note = None, ""
    if mode == "":
        hit = 1
    elif mode == "fixed":
        hit = _number(labels, "kill-value", 1, 1000)
    elif mode in {"fixed-percent", "random-max-percent"}:
        percent = _number(labels, "kill-value", 1, 100)
        hit = replicas * percent // 100
        if hit < 1:
            raise LeftOut(f"{percent}% of {replicas} replicas is less than one pod")
        if mode == "random-max-percent":
            note = (
                f"kube-monkey killed a share at random, up to {percent}%. Tremor kills "
                f"{percent}% each time"
            )
    elif mode == "kill-all":
        hit = replicas
    else:
        raise LeftOut(f"{_PREFIX}kill-mode is {mode!r}, which is not a mode this knows")
    if hit >= replicas:
        raise LeftOut(f"it would lose every pod it has ({replicas}), which is an outage by design")
    if hit > MAX_PODS_CEILING:
        raise LeftOut(f"{hit} pods at once is over the limit of {MAX_PODS_CEILING}")
    return hit, percent, note


def _target(obj: dict[str, Any], args: argparse.Namespace, config: ToolConfig) -> Target:
    kind = _KINDS[obj["kind"]]
    if kind is None:
        raise LeftOut("workloadRef does not cover a DaemonSet")
    metadata = obj.get("metadata") or {}
    namespace = metadata.get("namespace") or args.namespace
    if not namespace:
        raise LeftOut("it has no namespace; give one with --namespace")
    if namespace in config.all_protected_namespaces():
        raise LeftOut(f"namespace {namespace!r} is protected and cannot be targeted")
    replicas = _spec(obj).get("replicas")
    if replicas is None:
        raise LeftOut(
            "it does not say how many replicas it has, perhaps because an autoscaler decides; "
            "read it from the cluster with kubectl get -o yaml"
        )
    if replicas in (0, 1):
        raise LeftOut(f"with {'one replica' if replicas else 'no replicas'}, there is no spare pod")
    try:
        return Target.model_validate(
            {
                "type": kind,
                "name": metadata.get("name"),
                "namespace": namespace,
                "replicas": replicas,
                "runner_namespace": args.runner_namespace,
                "engine": default_engine(config),
            }
        )
    except ValidationError as exc:
        raise LeftOut(plain_problems(exc)) from exc


def _schedule_text(schedule: Schedule, one_day_in: int) -> str:
    times = schedule.random
    if times is None:
        raise ValueError("a random schedule is needed")
    return f"""\
  schedule:
    timeZone: {scalar(schedule.time_zone)}
    random:
      days: [{", ".join(times.days)}]
      start: "{times.start}"
      end: "{times.end}"
      oneDayIn: {one_day_in}  # on average, from kube-monkey/mtbf
"""


def convert(
    obj: dict[str, Any], schedule: Schedule, args: argparse.Namespace, config: ToolConfig
) -> tuple[Target, Starter, str, str]:
    """The experiment for one opted-in workload, and a note for people if there is one.

    Raises :class:`LeftOut` with the reason if there cannot be one.
    """
    t = _target(obj, args, config)
    pods = _labels(_spec(obj).get("template"))
    labels = {**pods, **_labels(obj)}
    opt_in = _opt_in_label(pods)
    one_day_in = _number(labels, "mtbf", 1, 365)
    hit, percent, note = _kills(labels, t.replicas)
    share = f"percent: {percent}  # rounded down\n" if percent is not None else ""
    limit = f"  # refuse if {t.name} has grown and the share is more" if share else ""
    gone = "one pod" if hit == 1 else f"{hit} pods"
    starter = replace(
        loses_a_pod(t),
        about=(
            f"Takes over from kube-monkey: {gone} of {t.name} deleted at a time nobody chose.\n"
            "Each run checks the service first, watches it, and records every pod it killed.\n"
            "Pods without the opt-in label are never touched, so removing it from the pod\n"
            "template opts out." + (f"\n{note}." if note else "")
        ),
        description=f"Delete {gone} of {t.name} at a random time.",
        hypothesis=(
            f"With {gone} gone, the rest of {t.name} stays available, and "
            f"{'the pod is' if hit == 1 else 'they are'} replaced in time."
        ),
        radius=f"optInLabel: {scalar(opt_in)}\n{share}maxPods: {hit}{limit}",
        at_least=t.replicas - hit,
    )
    return t, starter, render(t, CASE, starter) + _schedule_text(schedule, one_day_in), note


def _read(paths: list[str]) -> list[dict[str, Any]]:
    """Every object in the files. Raises ValueError, whose text is for the user."""
    found: list[dict[str, Any]] = []
    for path in paths:
        try:
            text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
            for document in yaml.safe_load_all(text):
                found += _objects(document)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            raise ValueError(f"cannot read {path}: {exc}") from exc
    return found


def _needs(targets: list[tuple[Target, Starter]]) -> str:
    spaces = sorted({t.namespace for t, _ in targets})
    listed = f"namespaces: [{', '.join(map(scalar, spaces))}]"
    return (
        "For the in-cluster runner, add these to your Helm values:\n\n"
        f"faults:\n  {targets[0][1].chart_fault}:\n    {listed}\nprobes:\n  kubernetes:\n"
        f"    {listed}\n\n"
        "and label each namespace, in git if that is where it is managed:\n\n"
        + "".join(f"kubectl label namespace {s} {label_prefix()}/chaos=allowed\n" for s in spaces)
    )


def cmd_kube_monkey(args: argparse.Namespace) -> int:
    try:
        config = load_tool_config()
        schedule = Schedule.model_validate(
            {"timeZone": args.time_zone, "random": {"start": args.start, "end": args.end}}
        )
        workloads = [o for o in _read(args.files) if _opted_in(o)]
        if not workloads:
            raise ValueError(f"no workload there is labelled {_PREFIX}enabled=enabled")
        files: dict[Path, str] = {}
        made: list[tuple[Target, Starter]] = []
        notes: list[str] = []
        left_out: list[str] = []
        for obj in workloads:
            metadata = obj.get("metadata") or {}
            what = f"{str(obj['kind']).lower()}/{metadata.get('name')}"
            if metadata.get("namespace"):
                what += f" in {metadata['namespace']}"
            try:
                target, starter, text, note = convert(obj, schedule, args, config)
            except LeftOut as exc:
                left_out.append(f"left out {what}: {exc}")
                continue
            parse_experiment(text)
            path = Path(args.dir) / target.namespace / target.name / f"{CASE}.yaml"
            if path in files:
                raise ValueError(f"{what} is there twice")
            files[path] = text
            made.append((target, starter))
            if note:
                notes.append(f"{what}: {note}")
    except ValidationError as exc:
        problems = "; ".join(e["msg"].removeprefix("Value error, ") for e in exc.errors())
        print(f"nothing was written: {problems}", file=sys.stderr)
        return EXIT_USAGE
    except (ValueError, ToolConfigError) as exc:
        print(f"nothing was written: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if not write_new(files):
        return EXIT_USAGE
    for line in [*notes, *left_out]:
        print(line)
    if made:
        print(f"\n{_needs(made)}")
        print(
            "Read each file, then commit it. Nothing runs until someone approves it. Stop "
            "kube-monkey first, or both will kill pods."
        )
    return EXIT_LEFT_OUT if left_out else EXIT_OK


def add_parser(sub: Any) -> None:
    parser = sub.add_parser(
        "kube-monkey",
        help="write experiments on a random schedule from kube-monkey's labels",
        description="Write one experiment for each workload labelled for kube-monkey. Contacts "
        "no cluster. Exits 1 if it had to leave a workload out.",
    )
    parser.add_argument(
        "files",
        nargs="+",
        metavar="FILE",
        help="manifests of Deployments and StatefulSets, or - for standard input, as from "
        "kubectl get deployments,statefulsets,daemonsets -A -o yaml",
    )
    parser.add_argument("--namespace", help="namespace of the workloads that name none")
    parser.add_argument(
        "--start", default="10:00", help="start of the daily window (default: %(default)s)"
    )
    parser.add_argument(
        "--end", default="16:00", help="end of the daily window (default: %(default)s)"
    )
    parser.add_argument("--time-zone", default="UTC", help="default: %(default)s")
    parser.add_argument("--dir", default=DEFAULT_DIR, help="default: %(default)s")
    parser.add_argument(
        "--runner-namespace",
        default=DEFAULT_RUNNER_NAMESPACE,
        help="namespace the in-cluster runner is in, where Experiments go (default: %(default)s)",
    )
    parser.set_defaults(func=cmd_kube_monkey)
