"""Write a run's evidence as JSON (for machines) and Markdown (for git and humans)."""

from __future__ import annotations

from pathlib import Path

from tremor.external import ExternalRun
from tremor.runner import ProbeResult, RunResult, RunStatus
from tremor.schema import (
    ContainerKillFault,
    Experiment,
    ExternalFault,
    InPodFault,
    TrafficFault,
    is_traffic_fault,
)

#: Above this many probe results the Markdown timeline lists failures only.
TIMELINE_FULL_LIMIT = 50


def _code_list(names: list[str]) -> str:
    return ", ".join(f"`{n}`" for n in names) if names else "none"


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _phase_summary(results: list[ProbeResult], name: str, phase: str) -> str:
    hits = [r for r in results if r.name == name and r.phase == phase]
    if not hits:
        return "-"
    if phase == "during":
        return f"{sum(r.ok for r in hits)}/{len(hits)}"
    return "pass" if all(r.ok for r in hits) else "fail"


def _probe_sections(result: RunResult) -> list[str]:
    probes = result.experiment.steady_state.probes
    lines = ["## Steady-state probes", ""]
    if not probes:
        return [*lines, "None declared.", ""]
    lines += [
        "| Probe | Type | Before | During (passed/run) | After |",
        "| --- | --- | --- | --- | --- |",
    ]
    for p in probes:
        cols = [
            _phase_summary(result.probe_results, p.name, ph) for ph in ("before", "during", "after")
        ]
        lines.append(f"| {p.name} | {p.type} | {' | '.join(cols)} |")

    rows = result.probe_results
    lines += ["", "## Probe timeline", ""]
    if len(rows) > TIMELINE_FULL_LIMIT:
        rows = [r for r in rows if not r.ok]
        lines += [
            f"{len(result.probe_results)} probe results; showing failures only. "
            "The full timeline is in report.json.",
            "",
        ]
    if not rows:
        return [*lines, "No failures.", ""]
    lines += ["| t (s) | Phase | Probe | Result | Detail |", "| --- | --- | --- | --- | --- |"]
    lines += [
        f"| {r.elapsed_seconds:.1f} | {r.phase} | {r.name} | {'pass' if r.ok else 'FAIL'} "
        f"| {_cell(r.detail)} |"
        for r in rows
    ]
    return [*lines, ""]


#: Past and dry-run verbs for the Fault section, by fault type.
_VERBS = {
    "pod-delete": ("Deleted", "Would delete"),
    "node-cordon": ("Cordoned", "Would cordon"),
    "node-drain": ("Drained", "Would drain"),
    "node-stop": ("Stopped", "Would stop"),
    "host-stress": ("Stressed", "Would stress"),
    "runtime-outage": ("Took down the runtime on", "Would take down the runtime on"),
    "control-plane-stop": ("Stopped", "Would stop"),
    "scale-down": ("Scaled down", "Would scale down"),
    "rollout-restart": ("Restarted", "Would restart"),
    "pod-stress": ("Stressed", "Would stress"),
    "container-kill": ("Killed one container in", "Would kill one container in"),
    "network-latency": ("Delayed traffic of", "Would delay traffic of"),
    "network-loss": ("Dropped packets of", "Would drop packets of"),
    "network-partition": ("Cut off", "Would cut off"),
    "http-delay": ("Delayed requests to", "Would delay requests to"),
    "http-abort": ("Aborted requests to", "Would abort requests to"),
    "tcp-latency": ("Slowed connections through", "Would slow connections through"),
    "tcp-bandwidth": (
        "Limited the bandwidth of connections through",
        "Would limit the bandwidth of connections through",
    ),
    "tcp-timeout": ("Stalled connections through", "Would stall connections through"),
    "tcp-reset": ("Reset connections through", "Would reset connections through"),
    "network-bandwidth": ("Limited the bandwidth of", "Would limit the bandwidth of"),
}


def _parameters(parameters: dict[str, str]) -> str:
    return _code_list([f"{name}={value}" for name, value in parameters.items()])


def _untouched(result: RunResult, otherwise: str) -> str:
    """Why there is nothing to say about the fault or its restore."""
    if result.blast_radius_enforced:
        return otherwise
    return "Another tool's to do. Tremor cannot tell whether it happened."


def _observed(result: RunResult) -> str:
    """The banner of a run whose fault was another tool's."""
    text = "> Observe mode: an external tool injected the fault. Tremor did not enforce the "
    if result.status is RunStatus.ABORTED:
        return text + "blast radius."
    return text + "blast radius and did not abort."


def _external(run: ExternalRun) -> str:
    times = ", ".join(
        f"{word} {at}"
        for word, at in (("started", run.started_at), ("stopped", run.stopped_at))
        if at
    )
    text = f"{run.tool} `{run.name}`, execution `{run.run}`: {run.status}"
    return _cell(f"{text} ({times})" if times else text)


def describe_approval(result: RunResult) -> str:
    if not result.approval_signatures:
        return f"{result.approved_by} (a name only, not authenticated)"
    how = {"ssh": "signed with SSH key", "console": "signed in to the console, key"}
    return "; ".join(
        f"{s.approver} ({how[s.method]} {s.key_fingerprint})" for s in result.approval_signatures
    )


def _blast_radius(exp: Experiment, enforced: bool) -> str:
    br = exp.blast_radius
    parts = [f"namespace `{br.namespace}`"]
    if br.workload_ref is not None:
        parts.append(f"`{br.workload_ref.ref}`")
    else:
        parts.append(f"selector `{_cell(br.label_selector or '')}`")
    if br.opt_in_label is not None:
        parts.append(f"labelled {_code_list([br.opt_in_label])}")
    if br.exclude_labels:
        parts.append(f"not labelled {_code_list(br.exclude_labels)}")
    if not enforced:
        return ", ".join([*parts, "not enforced"])
    if is_traffic_fault(exp):
        return ", ".join([*parts, "watched, no pod is picked"])
    if br.percent is not None:
        parts.append(f"{br.percent}% of the pods")
    parts.append(f"max {br.max_pods} pod(s)")
    if br.pod_disruption_budgets == "ignore":
        parts.append("PodDisruptionBudgets ignored")
    return ", ".join(parts)


def render_markdown(result: RunResult) -> str:
    exp = result.experiment
    elapsed = (result.finished_at - result.started_at).total_seconds()
    lines = [
        f"# {exp.metadata.name}",
        "",
        *(
            [
                _observed(result),
                "",
            ]
            if not result.blast_radius_enforced
            else []
        ),
        *(
            [
                "> In progress: Tremor wrote this record before injecting the fault and "
                "replaces it when the run ends. If you are reading it later, the run stopped "
                "before it could restore. Run the steps under Manual restore needed.",
                "",
            ]
            if result.status is RunStatus.IN_PROGRESS
            else []
        ),
        f"**Verdict:** {result.verdict.value}",
        "",
        f"**Status:** {result.status.value}" + (" (dry run)" if result.dry_run else ""),
        "",
        f"**Hypothesis:** {exp.hypothesis}",
        "",
    ]
    if result.abort_reason:
        lines += [f"**Abort reason:** {result.abort_reason}", ""]
    if result.error:
        lines += [f"**Error:** {result.error}", ""]
    lines += [
        "| Field | Value |",
        "| --- | --- |",
        f"| Engine | {result.engine}"
        + (f" (chosen by {result.engine_chosen_by}) |" if result.engine_chosen_by else " |"),
        f"| Cluster UID | {f'`{result.cluster_uid}`' if result.cluster_uid else 'not recorded'} |",
        f"| Fault | {exp.fault.type} |",
        *(
            [f"| Effect | {_cell(exp.fault.summary())} |"]
            if isinstance(exp.fault, InPodFault | TrafficFault | ExternalFault)
            else []
        ),
        *(
            [
                f"| Scenario | {_cell(result.scenario.label)}, "
                f"generation {result.scenario.generation} |",
                f"| Aimed at | {_cell(_parameters(result.scenario.parameters))} |",
            ]
            if result.scenario is not None
            else []
        ),
        *(
            [f"| Injected by | {_external(result.external_run)} |"]
            if result.external_run is not None
            else []
        ),
        f"| Blast radius | {_blast_radius(exp, result.blast_radius_enforced)} |",
        *([f"| Nodes | {_code_list(exp.nodes.names)} |"] if exp.nodes is not None else []),
        f"| Duration | {elapsed:.1f}s, within a watch of {exp.duration_seconds}s |"
        if result.scenario is not None
        else f"| Duration | {exp.duration_seconds}s planned, {elapsed:.1f}s elapsed |",
        f"| Probe interval | {exp.steady_state.interval_seconds}s |",
        *(
            [f"| Approved by | {_cell(describe_approval(result))} |"]
            if result.approved_by is not None
            else []
        ),
        f"| Started | {result.started_at.isoformat()} |",
        f"| Finished | {result.finished_at.isoformat()} |",
        f"| Tremor | {result.tremor_version} |",
        *(
            [f"| Lifecycle | {result.lifecycle_state.value} |"]
            if result.lifecycle_state is not None
            else []
        ),
        "",
        "## Fault",
        "",
    ]
    if result.injection is None:
        lines.append(_untouched(result, "No fault was injected."))
    else:
        done, planned = _VERBS.get(exp.fault.type, ("Deleted", "Would delete"))
        verb = planned if result.injection.dry_run else done
        if isinstance(exp.fault, ContainerKillFault):
            verb = verb.replace("one container", f"container `{exp.fault.container}`")
        lines.append(f"{verb}: {_code_list(result.injection.targets)}.")
        if kills := result.injection.details.get("kills"):
            lines += ["", "| Pod | Owner | Node | Deleted at |", "| --- | --- | --- | --- |"]
            lines += [
                f"| `{k['pod']}` | {k['owner'] or 'none'} | {k['node'] or 'unknown'} | {k['at']} |"
                for k in kills
            ]
        if peers := result.injection.details.get("peers"):
            lines += ["", f"Peer pods, also touched: {_code_list(peers)}."]
        if addresses := result.injection.details.get("apiServer"):
            lines += ["", f"API server addresses the fault covers: {_code_list(addresses)}."]
    if result.halt_note:
        lines += ["", f"Halt: {result.halt_note}."]

    lines += ["", "## Restore", ""]
    if result.restore is None:
        lines.append(_untouched(result, "Not needed: no fault was applied."))
    else:
        word = "restored" if result.restore.ok else "NOT restored"
        lines.append(f"Blast radius {word}: {result.restore.detail}.")
        if result.restore.manual_actions:
            lines += [
                "",
                "## Manual restore needed",
                "",
                "Tremor could not undo the fault through the API. Run these by hand:",
                "",
                *(f"- `{step}`" for step in result.restore.manual_actions),
            ]

    lines += ["", "## Targets", "", "| When | Pods | Ready |", "| --- | --- | --- |"]
    for label, snap in (("Before", result.before), ("After", result.after)):
        if snap is None:
            lines.append(f"| {label} | unavailable | unavailable |")
        else:
            lines.append(f"| {label} | {_code_list(snap.pods)} | {len(snap.ready)} |")
    lines += ["", *_probe_sections(result)]
    return "\n".join(lines)


def run_directory(result: RunResult, report_dir: Path | str) -> Path:
    """Where a run's record goes, from its experiment and the moment it started."""
    stamp = result.started_at.strftime("%Y%m%dT%H%M%S.%fZ")
    return Path(report_dir) / result.experiment.metadata.name / stamp


def write_report(
    result: RunResult, report_dir: Path | str, *, out_dir: Path | None = None
) -> tuple[Path, Path]:
    """Write ``<report_dir>/<experiment>/<UTC timestamp>/report.{json,md}``.

    With ``out_dir``, write there instead, replacing an earlier record of the same run.
    """
    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        return _write_files(result, out_dir)
    first = out = run_directory(result, report_dir)
    suffix = 1
    while out.exists():
        out = first.with_name(f"{first.name}-{suffix}")
        suffix += 1
    out.mkdir(parents=True)
    return _write_files(result, out)


def _replace(path: Path, text: str) -> None:
    """Write via a temporary file and rename, so a reader never sees half a record."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _write_files(result: RunResult, out: Path) -> tuple[Path, Path]:
    json_path = out / "report.json"
    md_path = out / "report.md"
    _replace(json_path, result.model_dump_json(indent=2, by_alias=True) + "\n")
    _replace(md_path, render_markdown(result))
    return json_path, md_path
