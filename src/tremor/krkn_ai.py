"""Record each scenario of a Krkn-AI run as an observe run of its own.

Krkn-AI searches for the faults that hurt an application most. It runs one scenario after
another and has no hook that Tremor could use to start a watch for each. So one watch covers
the whole search (``tremor observe``, or a watch-only Experiment in the cluster), and this
module cuts that watch's report into one record per scenario afterwards, using the start and
end times in Krkn-AI's result files. Each record is judged by the rule a watch is judged by:

- the last check of each probe before the scenario must have passed, or the application was
  not steady and the scenario proves nothing;
- the checks during the scenario count against ``toleratedFailures`` and abort conditions;
- the last check of each probe in the scenario must have passed. Krkn-AI's ``wait_duration``
  is part of a scenario, so this is the check after its fault.

Nothing here runs, stops or configures Krkn-AI. The file layout is that of Krkn-AI's source
at commit a4f1017 (December 2026), which has no stable release to refer to.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from tremor import __version__
from tremor.runner import (
    EXTERNAL_ENGINE,
    ObservedScenario,
    ProbeResult,
    RunResult,
    RunStatus,
    Verdict,
    observed_symptoms,
    refuted_so_far,
)

TOOL = "Krkn-AI"
#: Krkn-AI's own exit codes for a scenario it carried out. 2 is krkn's health check failing.
_CARRIED_OUT = frozenset({0, 2})
#: The fitness score Krkn-AI gives a scenario that did not run as configured.
_NOT_SCORED = -1.0
#: Every UTC offset in use is a multiple of this.
_OFFSET_STEP = timedelta(minutes=15)
#: How soon after its start Krkn-AI must begin a scenario for the offset to be certain.
_PROMPT = timedelta(minutes=5)
#: How far a scenario may stick out of the run it belongs to.
_SLACK = timedelta(seconds=5)


class KrknAiError(Exception):
    """The results or the watch cannot be used."""


@dataclass(frozen=True)
class KrknScenario:
    generation: int
    id: str
    name: str
    return_code: int
    #: False if Krkn-AI cancelled it, or did not score it because krkn could not run it.
    carried_out: bool
    started_at: datetime
    finished_at: datetime
    parameters: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class KrknRun:
    run_id: str
    #: In the order they ran.
    scenarios: list[KrknScenario]
    #: Results that Krkn-AI copied from an earlier scenario: the copy's id, and that one's.
    reused: dict[str, str]


# --- Krkn-AI's files ------------------------------------------------------------------


def _read(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise KrknAiError(f"cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise KrknAiError(f"{path} is not a Krkn-AI file: expected a mapping")
    return data


def _when(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    # fromisoformat accepts "Z" only from Python 3.11.
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _scenario(path: Path) -> KrknScenario:
    data = _read(path)
    try:
        spec = data["scenario"]
        code = int(data["returncode"])
        score = (data.get("fitness_result") or {}).get("fitness_score")
        return KrknScenario(
            generation=int(data["generation_id"]),
            id=str(data["scenario_id"]),
            name=str(spec.get("name") or "unnamed"),
            return_code=code,
            carried_out=data.get("outcome") != "cancelled"
            and (code in _CARRIED_OUT or score not in (None, _NOT_SCORED)),
            started_at=_when(data["start_time"]),
            finished_at=_when(data["end_time"]),
            parameters={str(p["name"]): str(p["value"]) for p in spec.get("parameters") or [] if p},
        )
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise KrknAiError(
            f"{path} is not a scenario result Tremor understands: {type(exc).__name__}: {exc}"
        ) from exc


def _summary_time(summary: dict[str, Any], key: str) -> datetime | None:
    """A time from ``results.json``, where they carry a time zone."""
    try:
        at = _when(summary[key])
    except (KeyError, ValueError):
        return None
    return at if at.tzinfo is not None else None


def _infer_offset(first: datetime, began: datetime | None) -> timedelta:
    """How far Krkn-AI's clock is ahead of UTC.

    It writes a scenario's times in local time with nothing to say so. It writes when the
    whole run began with a zone, and starts the first scenario straight after that.
    """
    if began is not None:
        ahead = first - began.astimezone(timezone.utc).replace(tzinfo=None)
        offset = (ahead + _SLACK) // _OFFSET_STEP * _OFFSET_STEP
        if ahead - offset <= _PROMPT:
            return offset
    raise KrknAiError(
        "cannot tell which time zone Krkn-AI ran in: results.json has no start time, or the "
        "first scenario came long after it. Give it with --utc-offset, such as +00:00 for a "
        "container"
    )


def _in_utc(s: KrknScenario, offset: timedelta) -> KrknScenario:
    def fix(at: datetime) -> datetime:
        if at.tzinfo is not None:
            return at.astimezone(timezone.utc)
        return (at - offset).replace(tzinfo=timezone.utc)

    return KrknScenario(
        **{**s.__dict__, "started_at": fix(s.started_at), "finished_at": fix(s.finished_at)}
    )


def _by_id(s: KrknScenario) -> tuple[int, int, str]:
    # The baseline runs first. The others are numbered in the order Krkn-AI took them up.
    return (s.generation, int(s.id) if s.id.isdigit() else -1, s.id)


def load_run(results: Path | str, *, utc_offset: timedelta | None = None) -> KrknRun:
    """Read the directory Krkn-AI wrote for one run, ``<output>/<run uuid>``."""
    root = Path(results)
    paths = [p for f in ("yaml", "json") for p in sorted(root.glob(f"{f}/generation_*/*.{f}"))]
    if not paths:
        raise KrknAiError(
            f"{root} has no scenario results. Give the directory of one run, which holds "
            "yaml/generation_0 or json/generation_0"
        )
    summary = _read(root / "results.json") if (root / "results.json").exists() else {}
    began, ended = (_summary_time(summary, key) for key in ("start_time", "end_time"))

    ran: dict[tuple[datetime, datetime], KrknScenario] = {}
    reused: dict[str, str] = {}
    for s in sorted((_scenario(p) for p in paths), key=_by_id):
        # Krkn-AI does not run a scenario twice. It saves the first result again, times and
        # all, under a new number.
        first = ran.setdefault((s.started_at, s.finished_at), s)
        if first is not s:
            reused[s.id] = first.id
    naive = [s.started_at for s in ran.values() if s.started_at.tzinfo is None]
    offset = utc_offset
    if offset is None:
        offset = _infer_offset(min(naive), began) if naive else timedelta()
    scenarios = sorted((_in_utc(s, offset) for s in ran.values()), key=lambda s: s.started_at)
    for s in scenarios:
        if (
            s.finished_at < s.started_at
            or (began is not None and s.started_at < began - _SLACK)
            or (ended is not None and s.finished_at > ended + _SLACK)
        ):
            raise KrknAiError(
                f"the times of scenario {s.id} ({s.started_at.isoformat()} to "
                f"{s.finished_at.isoformat()}) do not fit the run in results.json. Did the "
                "clock or the time zone change during it?"
            )
    return KrknRun(
        run_id=str(summary.get("run_id") or root.name), scenarios=scenarios, reused=reused
    )


# --- the watch ------------------------------------------------------------------------


def load_watch(path: Path | str) -> RunResult:
    """The ``report.json`` of a finished watch."""
    try:
        watch = RunResult.model_validate_json(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise KrknAiError(f"cannot read the watch {path}: {exc}") from exc
    if watch.engine != EXTERNAL_ENGINE:
        raise KrknAiError(f"{path} is not a watch: Tremor injected a fault of its own in it")
    if watch.scenario is not None:
        raise KrknAiError(f"{path} is the record of one scenario. Give the watch it came from")
    return watch


def _checks(
    watch: RunResult, scenario: KrknScenario
) -> tuple[list[ProbeResult], list[ProbeResult], list[ProbeResult]]:
    """Each probe's last check before the scenario, those during it, and the last one in it."""
    start, end = scenario.started_at, scenario.finished_at
    before: list[ProbeResult] = []
    during: list[ProbeResult] = []
    after: list[ProbeResult] = []
    for probe in watch.experiment.steady_state.probes:
        mine = [r for r in watch.probe_results if r.name == probe.name]
        before += [r for r in mine if r.at < start][-1:]
        within = [r for r in mine if start <= r.at <= end]
        during += within[:-1]
        after += within[-1:]
    during.sort(key=lambda r: r.at)
    return before, during, after


def _as_phase(checks: list[ProbeResult], phase: str, start: datetime) -> list[ProbeResult]:
    return [
        r.model_copy(
            update={
                "phase": phase,
                "elapsed_seconds": round(max(0.0, (r.at - start).total_seconds()), 3),
            }
        )
        for r in checks
    ]


def _record(run_id: str, scenario: KrknScenario, watches: Sequence[RunResult]) -> RunResult:
    watch = next(
        (
            w
            for w in watches
            if w.started_at < scenario.started_at and w.finished_at >= scenario.finished_at
        ),
        None,
    )
    experiment = watches[0].experiment
    probes = len(experiment.steady_state.probes)
    start = scenario.started_at
    before, during, after = _checks(watch, scenario) if watch is not None else ([], [], [])
    results = [
        *_as_phase(before, "before", start),
        *_as_phase(during, "during", start),
        *_as_phase(after, "after", start),
    ]
    seen_during = {r.name for r in during}

    status, verdict = RunStatus.FAILED, Verdict.INCONCLUSIVE
    error: str | None = None
    if watch is None:
        error = "no watch covered the scenario from start to end"
    elif not scenario.carried_out:
        error = (
            f"{TOOL} cancelled the scenario or could not run it as configured "
            f"(exit code {scenario.return_code})"
        )
    elif len(before) < probes or len(seen_during) < probes:
        error = "a probe was not checked before the scenario, or fewer than two times during it"
    elif not all(r.ok for r in before):
        status = RunStatus.NOT_STEADY
        error = "steady state not met when the scenario began, so it proves nothing"
    else:
        status = RunStatus.COMPLETED
        failed = refuted_so_far(experiment, results) or not all(r.ok for r in after)
        verdict = Verdict.REFUTED if failed else Verdict.HELD

    observed = ObservedScenario(
        tool=TOOL,
        run=run_id,
        generation=scenario.generation,
        id=scenario.id,
        name=scenario.name,
        return_code=scenario.return_code,
        watch_run_id=watch.run_id if watch is not None else None,
        parameters=scenario.parameters,
    )
    source = watch or watches[0]
    return RunResult(
        tremor_version=__version__,
        # The same scenario always gets the same id, so recording it again is harmless.
        run_id=hashlib.sha256(f"{run_id}\x1f{scenario.id}".encode()).hexdigest()[:12],
        experiment=experiment,
        engine=EXTERNAL_ENGINE,
        context=source.context,
        cluster_uid=source.cluster_uid,
        started_by=observed.label,
        # No file hash: the file's lifecycle state comes from the watch, not from its parts.
        approved_by=source.approved_by,
        approval_signatures=source.approval_signatures,
        status=status,
        verdict=verdict,
        symptoms=observed_symptoms(
            status=status,
            tripped=False,
            probe_results=results,
            before=None,
            restore=None,
            restore_timeout=experiment.restore.timeout_seconds,
        ),
        dry_run=False,
        blast_radius_enforced=False,
        scenario=observed,
        started_at=scenario.started_at,
        finished_at=scenario.finished_at,
        probe_results=results,
        error=error,
    )


def record_scenarios(run: KrknRun, watches: Sequence[RunResult]) -> list[RunResult]:
    """One record per scenario, in the order they ran."""
    if any(w.experiment != watches[0].experiment for w in watches):
        raise KrknAiError("the watches must all be of the same experiment, unchanged between them")
    return [_record(run.run_id, s, watches) for s in run.scenarios]
