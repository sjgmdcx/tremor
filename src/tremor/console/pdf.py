"""The PDF report of one run, drawn from its record alone.

Always light, because it is for print. Page one is the finding: verdict, chart, events and
who approved what. The rest is the evidence: probes, failed checks, targets and the
experiment as it ran. The checksum at the end shows which ``report.json`` it came from. It
is not a signature.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import yaml

from tremor.console.index import RecordError
from tremor.console.pdfwriter import PAGE_HEIGHT, PAGE_WIDTH, Document, wrap
from tremor.console.story import tell

MARGIN = 48.0
RIGHT = PAGE_WIDTH - MARGIN
ROOM = RIGHT - MARGIN
BOTTOM = PAGE_HEIGHT - 58
#: More failed checks than this are counted, not listed. report.json has them all.
MAX_FAILURES = 100

TEXT, MUTED, RULE, PANEL = "#191c21", "#43474f", "#c4c9d2", "#f1f3f8"
INK, FAIL, TICK = "#24527a", "#a3221b", "#46698a"
OUTCOMES = {
    "held": ("Held", "#c9efd3", "#0e4d2b"),
    "expected": ("Aborted, as expected", "#c9efd3", "#0e4d2b"),
    "refuted": ("Refuted", "#fcdcd8", "#7c1712"),
    "inconclusive": ("Inconclusive", "#e2e4e9", "#383c43"),
    "refused": ("Refused", "#e2e4e9", "#383c43"),
    "dry-run": ("Dry run", "#e2e4e9", "#383c43"),
    "in-progress": ("Not finished", "#ffdbc8", "#6b2c06"),
}
PHASES = {
    "Before": ("#e2e4e9", "#383c43"),
    "Fault": ("#ffdbc8", "#6b2c06"),
    "Restore": ("#d2e4ff", "#0b3456"),
    "After": ("#e2e4e9", "#383c43"),
}


def _when(stamp: Any) -> str:
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return str(stamp)
    return f"{parsed.day} {parsed:%B %Y, %H:%M:%S} {parsed.tzname() or ''}".strip()


class _Report:
    """Flows text down the page and starts another when it is full."""

    def __init__(self, title: str, created: datetime) -> None:
        self.doc = Document(title=title, created=created)
        self.y = 0.0
        self.page()

    def page(self) -> None:
        self.doc.add_page()
        self.y = MARGIN

    def need(self, height: float) -> None:
        if self.y + height > BOTTOM:
            self.page()

    def lines(
        self,
        text: str,
        *,
        x: float = MARGIN,
        room: float | None = None,
        font: str = "Helvetica",
        size: float = 9.5,
        colour: str = TEXT,
        leading: float = 1.4,
    ) -> None:
        for line in wrap(text, font, size, room if room is not None else RIGHT - x):
            self.need(size * leading)
            self.y += size * leading
            self.doc.text(x, self.y - size * 0.35, line, font=font, size=size, colour=colour)

    def heading(self, text: str) -> None:
        self.need(60)
        self.y += 14
        self.lines(text, font="Helvetica-Bold", size=11.5)
        self.y += 4

    def table(self, header: list[str], rows: list[list[str]], shares: list[float]) -> None:
        size, leading = 8.5, 12.0
        starts = [MARGIN + ROOM * sum(shares[:i]) for i in range(len(shares))]

        def row(cells: list[str], font: str, colour: str) -> None:
            wrapped = [
                wrap(cell, font, size, ROOM * share - 8)
                for cell, share in zip(cells, shares, strict=True)
            ]
            depth = max(len(w) for w in wrapped)
            self.need(min(depth * leading + 6, BOTTOM - MARGIN))
            for i in range(depth):
                self.need(leading)
                self.y += leading
                for x, cell in zip(starts, wrapped, strict=True):
                    if i < len(cell):
                        self.doc.text(x, self.y - 2, cell[i], font=font, size=size, colour=colour)
            self.y += 3
            self.doc.line(MARGIN, self.y, RIGHT, self.y, RULE, 0.4)
            self.y += 2

        row(header, "Helvetica-Bold", MUTED)
        for cells in rows:
            row(cells, "Helvetica", TEXT)

    def facts(self, pairs: list[tuple[str, str]], x: float, room: float) -> None:
        """Label and value pairs, one under the other."""
        for label, value in pairs:
            self.lines(label, x=x, room=room, size=7.5, colour=MUTED, leading=1.3)
            self.lines(value, x=x, room=room, size=9, leading=1.3)
            self.y += 4


def _chip(report: _Report, outcome: str) -> None:
    label, back, ink = OUTCOMES.get(outcome, OUTCOMES["inconclusive"])
    size = 9.5
    width = Document.width(label, "Helvetica-Bold", size) + 16
    report.doc.box(MARGIN, report.y, width, 18, back)
    report.doc.text(
        MARGIN + 8, report.y + 12.5, label, font="Helvetica-Bold", size=size, colour=ink
    )
    report.y += 24


def _summary(report: _Report, record: dict[str, Any], summary: dict[str, Any]) -> None:
    checks = record.get("probeResults", [])
    during = [c for c in checks if c["phase"] == "during"]
    restore = record.get("restore")
    tiles = [
        ("Checks passed during the fault", f"{sum(c['ok'] for c in during)} of {len(during)}"),
        ("Targets", str(summary["targets"])),
        ("Blast radius restored", "-" if not restore else ("Yes" if restore["ok"] else "No")),
        ("Restore time", "-" if not restore else f"{restore['waitedSeconds']:g}s"),
    ]
    gap, height = 8.0, 40.0
    width = (ROOM - gap * (len(tiles) - 1)) / len(tiles)
    report.need(height + 8)
    for i, (label, value) in enumerate(tiles):
        x = MARGIN + i * (width + gap)
        bad = value == "No"
        report.doc.box(x, report.y, width, height, "#fcdcd8" if bad else PANEL)
        colour = "#7c1712" if bad else TEXT
        report.doc.text(x + 8, report.y + 17, value, size=14, colour=colour)
        report.doc.text(x + 8, report.y + 31, label, size=7, colour=colour if bad else MUTED)
    report.y += height + 8


def _chart(report: _Report, record: dict[str, Any], story: dict[str, Any]) -> None:
    probes = record["experiment"].get("steadyState", {}).get("probes", [])
    total = float(story["totalSeconds"])
    if not probes or total <= 0:
        return
    report.heading("Probe checks over time")
    label_room = 104.0
    left, width = MARGIN + label_room, ROOM - label_room

    def at(seconds: float) -> float:
        return left + width * min(max(seconds, 0.0), total) / total

    def bands() -> None:
        for phase in story["phases"]:
            x, end = at(phase["start"]), at(phase["end"])
            back, ink = PHASES[phase["name"]]
            report.doc.box(x, report.y, max(end - x, 0.8), 14, back)
            if Document.width(phase["name"], "Helvetica-Bold", 7.5) + 8 < end - x:
                report.doc.text(
                    x + 4,
                    report.y + 10,
                    phase["name"],
                    font="Helvetica-Bold",
                    size=7.5,
                    colour=ink,
                )
        report.y += 18

    lane = 30.0
    report.need(18 + lane + 20)
    bands()
    for probe in probes:
        if report.y + lane + 20 > BOTTOM:
            report.page()
            bands()
        base = report.y + lane
        name = wrap(probe["name"], "Helvetica-Bold", 8, label_room - 8)[0]
        checks = [c for c in record.get("probeResults", []) if c["name"] == probe["name"]]
        failed = sum(not c["ok"] for c in checks)
        report.doc.text(MARGIN, base - 13, name, font="Helvetica-Bold", size=8)
        report.doc.text(
            MARGIN, base - 3, f"{len(checks)} checks, {failed} failed", size=7, colour=MUTED
        )
        report.doc.line(left, base, RIGHT, base, "#8a9099", 0.6)
        for check in checks:
            x = at(check["elapsedSeconds"])
            if check["ok"]:
                report.doc.line(x, base, x, base - 7, TICK, 1.1)
            else:
                report.doc.line(x, base, x, base - lane + 4, FAIL, 1.8)
        report.y = base + 4
    for share in (0, 0.25, 0.5, 0.75, 1):
        text = f"{total * share:.0f}s"
        offset = Document.width(text, "Helvetica", 7) * share
        report.doc.text(left + width * share - offset, report.y + 8, text, size=7, colour=MUTED)
    report.y += 14
    report.lines("A short mark is a check that passed. A tall one failed.", size=7.5, colour=MUTED)


def _events(report: _Report, story: dict[str, Any]) -> None:
    report.heading("What happened")
    for event in story["events"]:
        report.need(14)
        bad = event["kind"] in {"failure", "abort"}
        when = f"{event['seconds']:.1f}s"
        x = MARGIN + 40 - Document.width(when, "Helvetica", 8.5)
        report.doc.text(x, report.y + 9, when, size=8.5, colour=MUTED)
        report.lines(event["text"], x=MARGIN + 52, size=8.5, colour=FAIL if bad else TEXT)
        report.y += 2


def _manual_steps(report: _Report, record: dict[str, Any]) -> None:
    steps = (record.get("restore") or {}).get("manualActions") or []
    if not steps:
        return
    report.heading("Manual restore needed")
    report.lines("Tremor could not undo the fault. Run these by hand:", colour=FAIL)
    for step in steps:
        report.lines(step, x=MARGIN + 10, font="Courier", size=8.5)
        report.y += 2


def _approval(record: dict[str, Any]) -> str:
    name = record.get("approvedBy")
    if not name:
        return "not recorded"
    how = {"ssh": "signed with SSH key", "console": "signed in to the console, key"}
    signed = [
        f"{s['approver']} ({how.get(s['method'], s['method'])} {s['keyFingerprint']})"
        for s in record.get("approvalSignatures") or []
    ]
    return "; ".join(signed) or f"{name} (a name only, not authenticated)"


def _who_and_where(report: _Report, record: dict[str, Any], summary: dict[str, Any]) -> None:
    report.heading("Blast radius and approval")
    radius = record["experiment"]["blastRadius"]
    nodes = (record["experiment"].get("nodes") or {}).get("names")
    size = f"at most {radius.get('maxPods', 1)} pod(s)"
    left = [
        ("Namespace", summary["namespace"]),
        ("Selector", radius["labelSelector"]),
        ("Limit", f"nodes {', '.join(nodes)}" if nodes else size),
        ("Fault", f"{summary['faultType']}, {record['experiment'].get('duration')}s planned"),
    ]
    if record.get("blastRadiusEnforced") is False:
        left.append(("Observe mode", "Another tool injected the fault. Tremor enforced no limit."))
    right = [
        ("Approved by", _approval(record)),
        ("Started by", record.get("startedBy") or "not recorded"),
        ("Cluster context", record.get("context") or "not recorded"),
        ("Cluster UID", record.get("clusterUid") or "not recorded"),
        ("Engine", summary["engine"]),
    ]
    report.need(120)
    top, page = report.y, report.doc.page_count
    report.facts(left, MARGIN, ROOM / 2 - 12)
    end = report.y
    if report.doc.page_count == page:
        report.y = top
    report.facts(right, MARGIN + ROOM / 2, ROOM / 2)
    if report.doc.page_count == page:
        report.y = max(report.y, end)


def _probe_table(report: _Report, record: dict[str, Any]) -> None:
    probes = record["experiment"].get("steadyState", {}).get("probes", [])
    checks = record.get("probeResults", [])
    if not probes:
        return

    def passed(name: str, phase: str) -> str:
        hits = [c for c in checks if c["name"] == name and c["phase"] == phase]
        return f"{sum(c['ok'] for c in hits)} of {len(hits)}" if hits else "-"

    report.heading("Probes")
    report.table(
        ["Probe", "Passed before", "During", "After", "Tolerated"],
        [
            [
                f"{p['name']} ({p['type']})",
                *(passed(p["name"], phase) for phase in ("before", "during", "after")),
                str(p.get("toleratedFailures", 0)),
            ]
            for p in probes
        ],
        [0.4, 0.17, 0.14, 0.14, 0.15],
    )
    failed = [c for c in checks if not c["ok"]]
    if not failed:
        return
    report.heading("Failed checks")
    report.table(
        ["Time", "Phase", "Probe", "Detail"],
        [
            [f"{c['elapsedSeconds']:.1f}s", c["phase"], c["name"], c["detail"]]
            for c in failed[:MAX_FAILURES]
        ],
        [0.1, 0.12, 0.23, 0.55],
    )
    if len(failed) > MAX_FAILURES:
        report.lines(
            f"{len(failed) - MAX_FAILURES} more are in report.json.", size=8.5, colour=MUTED
        )


def _targets(report: _Report, record: dict[str, Any]) -> None:
    report.heading("Targets before and after")
    rows = []
    for label, key in (("Before", "before"), ("After", "after")):
        seen = record.get(key)
        if not seen:
            rows.append([label, "not recorded", "-"])
        elif seen.get("nodes"):
            rows.append([label, ", ".join(seen["nodes"]), str(len(seen["readyNodes"]))])
        else:
            rows.append([label, ", ".join(seen["pods"]) or "none", str(len(seen["ready"]))])
    report.table(["When", "Names", "Ready"], rows, [0.12, 0.76, 0.12])


def _experiment(report: _Report, record: dict[str, Any]) -> None:
    report.heading("The experiment as it ran")
    text = yaml.safe_dump(record["experiment"], sort_keys=False, allow_unicode=True, width=88)
    size, leading = 8.0, 10.5
    columns = int(ROOM / (0.6 * size))
    for line in text.splitlines():
        for start in range(0, max(len(line), 1), columns):
            report.need(leading)
            report.y += leading
            report.doc.text(
                MARGIN, report.y - 2, line[start : start + columns], font="Courier", size=size
            )


def _origin(report: _Report, record: dict[str, Any], sha256: str) -> None:
    report.heading("Where this came from")
    report.facts(
        [
            ("Run", str(record.get("runId") or "not recorded")),
            ("Started", _when(record["startedAt"])),
            ("Finished", _when(record["finishedAt"])),
            ("Tremor version", str(record.get("tremorVersion"))),
            ("Approved file hash", str(record.get("fileHash") or "not recorded")),
        ],
        MARGIN,
        ROOM,
    )
    report.lines("SHA-256 of report.json", size=7.5, colour=MUTED, leading=1.3)
    report.lines(sha256, font="Courier", size=8.5)
    report.lines("It shows the record is unchanged. It is not a signature.", size=8, colour=MUTED)


def _frame(report: _Report, name: str) -> None:
    """Page numbers need the count, so they are drawn last."""
    count = report.doc.page_count
    for page in range(count):
        number = f"Page {page + 1} of {count}"
        y = PAGE_HEIGHT - 32
        x = RIGHT - Document.width(number, "Helvetica", 7.5)
        report.doc.text(MARGIN, y, name, size=7.5, colour=MUTED, page=page)
        report.doc.text(x, y, number, size=7.5, colour=MUTED, page=page)


def render_pdf(record: dict[str, Any], summary: dict[str, Any], sha256: str) -> bytes:
    """Raises :class:`RecordError` if the record is not in a form it can draw."""
    story = tell(record, summary["outcome"])
    try:
        name = summary["experiment"]
        finished = datetime.fromisoformat(str(record["finishedAt"]).replace("Z", "+00:00"))
        report = _Report(f"{name}: Tremor experiment report", finished)
        report.lines("Tremor experiment report", font="Helvetica-Bold", size=9.5, colour=INK)
        report.lines(f"{name}, {_when(record['startedAt'])}", size=9, colour=MUTED)
        report.y += 4
        report.doc.line(MARGIN, report.y, RIGHT, report.y, TEXT, 1)
        report.y += 12
        _chip(report, summary["outcome"])
        report.lines(story["headline"], font="Helvetica-Bold", size=16, leading=1.25)
        report.y += 4
        report.lines(f"Hypothesis: {record['experiment']['hypothesis']}", colour=MUTED)
        report.y += 10
        _summary(report, record, summary)
        _manual_steps(report, record)
        _chart(report, record, story)
        _events(report, story)
        _who_and_where(report, record, summary)
        report.page()
        _probe_table(report, record)
        _targets(report, record)
        _experiment(report, record)
        _origin(report, record, sha256)
        _frame(report, name)
        return report.doc.render()
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise RecordError("the record is not in a form the PDF report can draw") from exc
