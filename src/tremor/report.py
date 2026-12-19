"""Write a run's evidence as JSON (for machines) and Markdown (for git and humans)."""

from __future__ import annotations

from pathlib import Path

from tremor.runner import RunResult


def _code_list(names: list[str]) -> str:
    return ", ".join(f"`{n}`" for n in names) if names else "none"


def render_markdown(result: RunResult) -> str:
    exp = result.experiment
    br = exp.blast_radius
    elapsed = (result.finished_at - result.started_at).total_seconds()
    lines = [
        f"# {exp.metadata.name}",
        "",
        f"**Status:** {result.status.value}" + (" (dry run)" if result.dry_run else ""),
        "",
        f"**Hypothesis:** {exp.hypothesis}",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Engine | {result.engine} |",
        f"| Fault | {exp.fault.type} |",
        f"| Blast radius | namespace `{br.namespace}`, selector `{br.label_selector}`, "
        f"max {br.max_pods} pod(s) |",
        f"| Duration | {exp.duration_seconds}s planned, {elapsed:.1f}s elapsed |",
        f"| Started | {result.started_at.isoformat()} |",
        f"| Finished | {result.finished_at.isoformat()} |",
        f"| Tremor | {result.tremor_version} |",
        "",
        "## Fault",
        "",
    ]
    if result.injection is None:
        lines.append("No fault was injected.")
    else:
        verb = "Would delete" if result.injection.dry_run else "Deleted"
        lines.append(f"{verb}: {_code_list(result.injection.targets)}.")
    if result.halt_note:
        lines += ["", f"Halt: {result.halt_note}."]
    if result.error:
        lines += ["", f"Error: {result.error}"]

    lines += ["", "## Targets", "", "| When | Pods | Ready |", "| --- | --- | --- |"]
    for label, snap in (("Before", result.before), ("After", result.after)):
        if snap is None:
            lines.append(f"| {label} | unavailable | unavailable |")
        else:
            lines.append(f"| {label} | {_code_list(snap.pods)} | {len(snap.ready)} |")

    lines += ["", "## Steady-state probes", ""]
    if not result.probes:
        lines.append("None declared.")
    else:
        lines += ["| Probe | Type | Outcome |", "| --- | --- | --- |"]
        lines += [f"| {p.name} | {p.type} | {p.outcome} |" for p in result.probes]
    lines.append("")
    return "\n".join(lines)


def write_report(result: RunResult, report_dir: Path | str) -> tuple[Path, Path]:
    """Write ``<report_dir>/<experiment>/<UTC timestamp>/report.{json,md}``."""
    stamp = result.started_at.strftime("%Y%m%dT%H%M%S.%fZ")
    base = Path(report_dir) / result.experiment.metadata.name
    out = base / stamp
    suffix = 1
    while out.exists():
        out = base / f"{stamp}-{suffix}"
        suffix += 1
    out.mkdir(parents=True)
    json_path = out / "report.json"
    md_path = out / "report.md"
    json_path.write_text(result.model_dump_json(indent=2, by_alias=True) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(result), encoding="utf-8")
    return json_path, md_path
