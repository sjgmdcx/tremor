"""The PDF report: real text, valid structure, the same bytes every time."""

from __future__ import annotations

import re
import zlib
from typing import Any

from tremor.console.index import summarise
from tremor.console.pdf import render_pdf
from tremor.console.pdfwriter import Document, wrap
from tremor.engines.base import RestoreResult
from tremor.runner import refused_run
from tremor.sink import SinkDelivery

from .console_records import experiment, record, result

SHA = "ab" * 32


def _render(**changes: Any) -> bytes:
    data = record(result(**changes))
    return render_pdf(data, summarise("demo/20261221T100000.000000Z", data), SHA)


def pages(pdf: bytes) -> list[str]:
    """The text each page draws, one string a line."""
    found = []
    for stream in re.findall(rb"stream\n(.*?)\nendstream", pdf, re.DOTALL):
        drawn = re.findall(rb"\((.*?)(?<!\\)\) Tj", zlib.decompress(stream), re.DOTALL)
        text = b"\n".join(drawn)
        found.append(re.sub(rb"\\([()\\])", rb"\1", text).decode("cp1252"))
    return found


def test_the_report_says_what_the_run_found() -> None:
    text = "\n".join(pages(_render(refuted=True)))
    for expected in (
        "demo",
        "Refuted",
        "web failed 3 checks in a row, so Tremor stopped the run",
        "Deleting one pod does not interrupt the service.",
        "in-cluster",
        "alice",
        "app=web",
        "Deleted web-1",
        "labelSelector: app=web",
        SHA,
    ):
        assert expected in text


def test_every_page_is_numbered() -> None:
    drawn = pages(_render())
    assert len(drawn) >= 2
    for number, text in enumerate(drawn, start=1):
        assert f"Page {number} of {len(drawn)}" in text


def test_the_same_record_gives_the_same_bytes() -> None:
    assert _render() == _render()


def test_the_cross_reference_table_points_at_every_object() -> None:
    pdf = _render()
    start = int(re.findall(rb"startxref\n(\d+)\n%%EOF", pdf)[0])
    assert pdf[start:].startswith(b"xref\n")
    offsets = re.findall(rb"(\d{10}) 00000 n ", pdf[start:])
    for number, offset in enumerate(offsets, start=1):
        assert pdf[int(offset) :].startswith(f"{number} 0 obj".encode())


def test_manual_steps_are_on_the_first_page() -> None:
    restore = RestoreResult(
        ok=False,
        detail="node still cordoned",
        waited_seconds=60,
        manual_actions=["kubectl uncordon n1"],
    )
    assert "kubectl uncordon n1" in pages(_render(restore=restore))[0]


def test_text_that_would_break_the_file_is_escaped() -> None:
    odd = experiment().model_copy(update={"hypothesis": r"a (b \ c) " + "é ş 漢 \u2014 done"})
    text = pages(_render(experiment=odd))[0]
    # Letters outside Windows-1252 lose their accent, or become a question mark.
    assert "a (b \\ c) é s ? \u2014 done" in text


def test_a_long_run_flows_onto_more_pages() -> None:
    many = [
        r.model_copy(update={"ok": bool(i % 2), "elapsed_seconds": float(i)})
        for i, r in enumerate(result().probe_results * 60)
    ]
    assert len(pages(_render(probe_results=many))) > 2


def test_long_words_are_broken_to_fit() -> None:
    lines = wrap("x" * 200, "Helvetica", 10, 100)
    assert "".join(lines) == "x" * 200
    assert all(Document.width(line, "Helvetica", 10) <= 100 for line in lines)


def test_the_cluster_uid_is_in_the_report() -> None:
    uid = "1b2c3d4e-0000-4000-8000-123456789abc"
    assert uid in "\n".join(pages(_render(cluster_uid=uid)))


def test_a_refused_run_says_why_and_that_nothing_ran() -> None:
    run = refused_run(experiment(), "outside the change windows", engine="kubernetes")
    data = record(run)
    text = "\n".join(pages(render_pdf(data, summarise("demo/1", data), SHA)))
    assert "Refused, so nothing was run: outside the change windows" in text


def test_the_first_page_has_the_fault_and_how_long_it_ran() -> None:
    workload = {"kind": "Deployment", "name": "web"}
    fault = {"type": "scale-down", "workload": workload, "replicas": 0}
    first = pages(_render(experiment=experiment(fault=fault)))[0]
    assert "deployment/web down to 0 replicas" in first
    assert "of 20s planned" in first
    assert "0 of 1 failed" in first
    assert "Restored" in first


def test_the_report_says_where_the_result_was_sent() -> None:
    sent = SinkDelivery(format="json", attempts=3, delivered=False, http_status=503)
    text = "\n".join(pages(_render(sink=sent)))
    assert "Sent to" in text
    assert "Not delivered after 3 attempts, HTTP 503" in text
    assert "Sent to" not in "\n".join(pages(_render()))
