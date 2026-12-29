"""What happened in a run, told from its record: a headline, events and phases.

The page and the PDF both draw this, so they cannot disagree. It states what Tremor
observed and never why it happened.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from tremor.console.describe import RecordError, as_yaml, deliveries, effect, limit, plan, schedule
from tremor.console.describe import plural as _plural
from tremor.report import _VERBS
from tremor.runner import RunStatus
from tremor.symptoms import Symptom

#: How a measuring probe words its value. See ``tremor.probes``.
_VALUE = re.compile(r"value (\S+) ")


def rounded(seconds: float) -> str:
    """A time to a tenth of a second, as the console's own pages show it."""
    return f"{round(seconds, 1):g}s"


def _seconds(record: dict[str, Any], stamp: Any) -> float | None:
    """Seconds from the start of the run to an ISO timestamp in the record."""
    try:
        start = datetime.fromisoformat(str(record["startedAt"]).replace("Z", "+00:00"))
        then = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        return round((then - start).total_seconds(), 1)
    except (ValueError, TypeError):
        return None


def _checks(record: dict[str, Any], phase: str) -> list[dict[str, Any]]:
    return [r for r in record.get("probeResults", []) if r["phase"] == phase]


def _probes(record: dict[str, Any]) -> list[dict[str, Any]]:
    probes: list[dict[str, Any]] = record["experiment"].get("steadyState", {}).get("probes", [])
    return probes


def _tripped(record: dict[str, Any]) -> tuple[str, int] | None:
    """The probe whose abort condition tripped, and its failures in a row at the end."""
    for condition in record["experiment"].get("abortConditions", []):
        streak = 0
        for check in _checks(record, "during"):
            if check["name"] == condition["probe"]:
                streak = 0 if check["ok"] else streak + 1
        if streak >= condition.get("consecutiveFailures", 1):
            return str(condition["probe"]), streak
    return None


def _refuted(record: dict[str, Any]) -> str:
    restore = record.get("restore")
    if restore and not restore["ok"]:
        return f"The blast radius was not restored: {restore['detail']}"
    for probe in _probes(record):
        failed = sum(
            1 for c in _checks(record, "during") if c["name"] == probe["name"] and not c["ok"]
        )
        tolerated = probe.get("toleratedFailures", 0)
        if failed > tolerated:
            return (
                f"{probe['name']} failed {_plural(failed, 'check')} during the fault "
                f"and {tolerated} are tolerated"
            )
    for check in _checks(record, "after"):
        if not check["ok"]:
            return f"{check['name']} still failed after the fault: {check['detail']}"
    return "The hypothesis was refuted"


_STOPPED_BY = {
    "kill-switch": "The kill switch stopped the run",
    "cancelled": "Whoever requested the run cancelled it or went silent",
    "interrupted": "The run was interrupted",
}


def headline(record: dict[str, Any], outcome: str) -> str:
    """The finding, in one sentence."""
    status = record["status"]
    if outcome == "in-progress":
        return "This record was written before the fault and never finished"
    if outcome == "refused":
        return f"Refused, so nothing was run: {record.get('error') or 'no reason was recorded'}"
    if outcome == "dry-run":
        return "Dry run: nothing was changed"
    if status == RunStatus.FAILED.value:
        return f"The run failed: {record.get('error') or 'no reason was recorded'}"
    if status == RunStatus.NOT_STEADY.value:
        return "A probe failed before the fault, so nothing was injected"
    if status == RunStatus.ABORTED.value:
        tripped = _tripped(record)
        if Symptom.ABORT_TRIPPED.value not in record.get("symptoms", []) or tripped is None:
            stopped = _STOPPED_BY.get(str(record.get("abortCause")), "The run was stopped")
            return f"{stopped} before it could test the hypothesis"
        text = (
            f"{tripped[0]} failed {_plural(tripped[1], 'check')} in a row, "
            "so Tremor stopped the run"
        )
        return f"{text}, as expected" if outcome == "expected" else text
    if outcome == "held":
        restore = record.get("restore")
        back = (
            f". The blast radius was back in {rounded(restore['waitedSeconds'])}" if restore else ""
        )
        return f"The hypothesis held{back}"
    if outcome == "refuted":
        return _refuted(record)
    return "The run could not test the hypothesis"


def _total(record: dict[str, Any]) -> float:
    checks = [c["elapsedSeconds"] for c in record.get("probeResults", [])]
    return max([_seconds(record, record["finishedAt"]) or 0.0, *checks, 0.0])


def _marks(record: dict[str, Any]) -> tuple[float, float, float] | None:
    """When the fault started, when it ended and when the blast radius was back.

    The record holds the first. The others follow from the checks and the planned
    duration, so they are right to about one probe interval.
    """
    injection = record.get("injection")
    if not injection or injection.get("dryRun"):
        return None
    total = _total(record)
    start = min(_seconds(record, injection.get("startedAt")) or 0.0, total)
    during = [c["elapsedSeconds"] for c in _checks(record, "during")]
    after = [c["elapsedSeconds"] for c in _checks(record, "after")]
    end = max([start, *during])
    if record["status"] == RunStatus.COMPLETED.value:
        end = max(end, start + float(record["experiment"].get("duration", 0)))
    limit = min([total, *after])
    end = max(start, min(end, limit))
    waited = float((record.get("restore") or {}).get("waitedSeconds", 0))
    return start, end, max(end, min(end + waited, limit))


def phases(record: dict[str, Any]) -> list[dict[str, Any]]:
    total = _total(record)
    marks = _marks(record)
    if marks is None:
        return [{"name": "Before", "label": "Before", "start": 0.0, "end": total}]
    start, end, restored = marks
    spans = [
        ("Before", 0.0, start),
        ("Fault", start, end),
        ("Restore", end, restored),
        ("After", restored, total),
    ]
    injection = record["injection"]
    fault = f"Fault: {injection['faultType']} on {_plural(len(injection['targets']), 'target')}"
    return [
        {"name": n, "label": fault if n == "Fault" else n, "start": a, "end": b}
        for n, a, b in spans
        if b > a
    ]


def _stopped(record: dict[str, Any]) -> dict[str, Any] | None:
    """When a run that was cut short stopped, for the line on the chart."""
    marks = _marks(record)
    if marks is None or record["status"] != RunStatus.ABORTED.value:
        return None
    by_probe = Symptom.ABORT_TRIPPED.value in record.get("symptoms", [])
    return {"seconds": marks[1], "text": "Abort" if by_probe else "Stopped"}


def _touched(record: dict[str, Any]) -> str | None:
    """Pods the fault reached beyond its targets."""
    injection = record.get("injection") or {}
    details = injection.get("details") or {}
    if details.get("peers"):
        words = "would also be touched" if injection.get("dryRun") else "also touched"
        return f"Peer pods, {words}: {', '.join(details['peers'])}"
    if details.get("evictions"):
        words = "that would be evicted" if injection.get("dryRun") else "evicted"
        return f"Pods {words}: {', '.join(details['evictions'])}"
    return None


def _recover(record: dict[str, Any]) -> str | None:
    ledger = record.get("ledger") or {}
    if ledger.get("state") != "open":
        return None
    why = f" ({ledger['detail']})" if ledger.get("detail") else ""
    return (
        f"The fault ledger entry {ledger['entry']} is still open{why}. "
        f"Run: tremor recover --run-id {record.get('runId')}"
    )


def _measured(detail: str) -> float | None:
    found = _VALUE.match(detail)
    try:
        return float(found[1]) if found else None
    except ValueError:
        return None


_CHECKS = {
    "available-replicas": "available replicas",
    "disruptions-allowed": "disruptions allowed",
    "restart-count": "restarts",
}


def _reads(probe: dict[str, Any]) -> str:
    """What a measuring probe compares."""
    if probe["type"] == "kubernetes":
        return f"Kubernetes, {_CHECKS.get(probe['check'], probe['check'])}"
    window = probe.get("range")
    if window:
        return f"Prometheus, {window['reduce']} over {window['window']}s"
    return "Prometheus,"


def _lanes(record: dict[str, Any]) -> list[dict[str, Any]]:
    """What each probe expects and, where it measures against an upper limit, each value."""
    lanes = []
    for probe in _probes(record):
        checks = [c for c in record.get("probeResults", []) if c["name"] == probe["name"]]
        most, expects = None, str(probe["type"])
        if probe["type"] == "http":
            expects = f"HTTP, expect {probe.get('expectStatus', 200)}"
        elif probe["type"] in {"prometheus", "kubernetes"}:
            expects = f"{_reads(probe)} {probe['comparator']} {probe['threshold']:g}"
            if probe["comparator"] in {"<", "<="} and probe["threshold"] > 0:
                most = probe["threshold"]
        values = [_measured(c["detail"]) if most is not None else None for c in checks]
        lanes.append({"name": probe["name"], "expects": expects, "limit": most, "values": values})
    return lanes


def _steady(record: dict[str, Any], phase: str, when: str) -> dict[str, Any] | None:
    checks = _checks(record, phase)
    if not checks:
        return None
    passed = sum(c["ok"] for c in checks)
    text = f"{passed} of {_plural(len(checks), 'check')} passed {when}"
    failed = [f"{c['name']}: {c['detail']}" for c in checks if not c["ok"]]
    return {
        "seconds": checks[0]["elapsedSeconds"],
        "kind": "failure" if failed else "check",
        "text": ". ".join([text, *failed]),
    }


def _failures(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Failed checks during the fault, with each probe's failures in a row as one event."""
    found: list[dict[str, Any]] = []
    running: dict[str, dict[str, Any]] = {}
    for check in _checks(record, "during"):
        name = check["name"]
        if check["ok"]:
            running.pop(name, None)
        elif name in running:
            running[name]["count"] += 1
        else:
            running[name] = {"count": 1, "seconds": check["elapsedSeconds"], "check": check}
            found.append(running[name])
    return [
        {
            "seconds": f["seconds"],
            "kind": "failure",
            "text": f"{f['check']['name']} failed "
            + (f"{f['count']} checks in a row" if f["count"] > 1 else "a check")
            + f": {f['check']['detail']}",
        }
        for f in found
    ]


def events(record: dict[str, Any]) -> list[dict[str, Any]]:
    total = _total(record)
    marks = _marks(record)
    _, ended, restored = marks or (0.0, total, total)
    found: list[dict[str, Any] | None] = [_steady(record, "before", "before the fault")]
    injection = record.get("injection")
    if injection:
        done, planned = _VERBS.get(injection["faultType"], ("Injected", "Would inject"))
        verb = planned if injection.get("dryRun") else done
        does = effect(record["experiment"])
        found.append(
            {
                "seconds": _seconds(record, injection.get("startedAt")) or 0.0,
                "kind": "fault",
                "text": f"{verb} {', '.join(injection['targets']) or 'nothing'}"
                + (f": {does}" if does else ""),
            }
        )
    found += _failures(record)
    if record.get("abortReason"):
        note = f". {record['haltNote']}" if record.get("haltNote") else ""
        found.append(
            {"seconds": ended, "kind": "abort", "text": f"Stopped: {record['abortReason']}{note}"}
        )
    restore = record.get("restore")
    if restore:
        word = "Restored" if restore["ok"] else "Not restored"
        found.append(
            {
                "seconds": restored,
                "kind": "restore" if restore["ok"] else "failure",
                "text": f"{word} after {rounded(restore['waitedSeconds'])}: {restore['detail']}",
            }
        )
    found.append(_steady(record, "after", "after the fault"))
    if record.get("error"):
        word = "Refused" if record["status"] == RunStatus.REFUSED.value else "Error"
        found.append({"seconds": total, "kind": "failure", "text": f"{word}: {record['error']}"})
    return sorted((e for e in found if e is not None), key=lambda e: float(e["seconds"]))


def tell(record: dict[str, Any], outcome: str) -> dict[str, Any]:
    """The whole account. Raises :class:`RecordError` for a record of another shape."""
    try:
        experiment = record["experiment"]
        return {
            "headline": headline(record, outcome),
            "events": events(record),
            "phases": phases(record),
            "totalSeconds": _total(record),
            "stopped": _stopped(record),
            "lanes": _lanes(record),
            "plan": plan(experiment),
            "limit": limit(experiment),
            "schedule": schedule(experiment),
            "touched": _touched(record),
            "recover": _recover(record),
            "deliveries": deliveries(record),
            "experiment": as_yaml(experiment),
        }
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise RecordError("the record's checks or fault are not in a known form") from exc
