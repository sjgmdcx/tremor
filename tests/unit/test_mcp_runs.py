"""The report tools an incident tool uses: what ran, when, and what was found."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from tremor.console.sources import DirectorySource, SourceError
from tremor.findings import derive_findings, write_findings
from tremor.mcp_server import REPORT_TOOLS, MCPServer

from .console_records import record, result, store

UID_A = "11111111-1111-1111-1111-111111111111"
UID_B = "22222222-2222-2222-2222-222222222222"


class BucketLike:
    """A store that is not a directory on this machine."""

    kind = "bucket"
    location = "s3://acme-chaos/private-prefix/"

    def __init__(self, root: Path) -> None:
        self._files = DirectorySource(root)
        self.broken = False

    def list(self) -> dict[str, str]:
        if self.broken:
            raise SourceError(f"reading from {self.location} failed")
        return self._files.list()

    def read(self, run: str, name: str) -> bytes:
        if self.broken:
            raise SourceError(f"reading from {self.location} failed")
        return self._files.read(run, name)


def _server(tmp_path: Path, **changes: Any) -> MCPServer:
    settings: dict[str, Any] = {
        "report_dir": tmp_path / "reports",
        "findings_dir": tmp_path / "findings",
        "approvals_dir": tmp_path / "approvals",
        "experiments_dir": tmp_path,
        "read_only": True,
        **changes,
    }
    return MCPServer(**settings)


def _tool(server: MCPServer, name: str, **arguments: Any) -> dict[str, Any]:
    reply = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert reply is not None
    payload: dict[str, Any] = json.loads(reply["result"]["content"][0]["text"])
    payload["_isError"] = reply["result"]["isError"]
    return payload


def _ids(out: dict[str, Any]) -> list[str]:
    assert out["_isError"] is False, out
    return [f"{r['experiment']}/{r['run']}" for r in out["runs"]]


def test_list_runs_gives_the_newest_first_with_what_an_investigation_needs(
    tmp_path: Path,
) -> None:
    old = store(tmp_path / "reports", result("checkout"))
    new = store(tmp_path / "reports", result("payments", refuted=True, minutes=30))

    out = _tool(_server(tmp_path), "list_runs")

    assert _ids(out) == [new, old]
    assert out["total"] == 2
    latest = out["runs"][0]
    assert latest["outcome"] == "refuted"
    assert latest["faultType"] == "pod-delete"
    assert latest["namespace"] == "shop"
    assert latest["startedAt"].startswith("2026-12-21T10:30:00")
    assert latest["finishedAt"].startswith("2026-12-21T10:30:30")
    assert latest["failedProbes"] == ["web"]
    assert latest["symptoms"] == ["probe_http_status", "abort_tripped"]
    assert latest["restoreOk"] is True


def test_a_listed_run_can_be_read_with_get_report(tmp_path: Path) -> None:
    store(tmp_path / "reports", result("checkout"))
    server = _server(tmp_path)
    (listed,) = _tool(server, "list_runs")["runs"]

    report = _tool(server, "get_report", experiment=listed["experiment"], run=listed["run"])

    assert report["verdict"] == "held"


def test_list_runs_leaves_out_internal_fields(tmp_path: Path) -> None:
    store(tmp_path / "reports", result(refuted=True, context="prod-admin", cluster_uid=UID_A))

    text = json.dumps(_tool(_server(tmp_path), "list_runs"))

    for internal in ("prod-admin", UID_A, "web.shop.svc", "HTTP 503", "consecutive"):
        assert internal not in text


@pytest.mark.parametrize(
    ("since", "until", "found"),
    [
        # Runs last 30 seconds from 10:00:00 and 10:30:00. An overlap is enough.
        ("2026-12-21T10:00:20Z", "2026-12-21T10:05:00Z", ["checkout"]),
        ("2026-12-21T10:00:31Z", "2026-12-21T10:29:59Z", []),
        ("2026-12-21T10:30:10+00:00", None, ["payments"]),
        ("2026-12-21T11:30:10+01:00", None, ["payments"]),
        # No zone means UTC.
        ("2026-12-21T10:30:10", None, ["payments"]),
        (None, "2026-12-21T10:10:00Z", ["checkout"]),
    ],
)
def test_list_runs_answers_what_ran_in_a_window(
    tmp_path: Path, since: str | None, until: str | None, found: list[str]
) -> None:
    store(tmp_path / "reports", result("checkout"))
    store(tmp_path / "reports", result("payments", minutes=30))
    window = {k: v for k, v in (("since", since), ("until", until)) if v is not None}

    out = _tool(_server(tmp_path), "list_runs", **window)

    assert [r["experiment"] for r in out["runs"]] == found


def test_list_runs_filters_by_experiment_namespace_and_outcome(tmp_path: Path) -> None:
    store(tmp_path / "reports", result("checkout"))
    store(tmp_path / "reports", result("payments", refuted=True, minutes=30))
    server = _server(tmp_path)

    assert len(_tool(server, "list_runs", experiment="checkout")["runs"]) == 1
    assert len(_tool(server, "list_runs", namespace="shop")["runs"]) == 2
    assert _tool(server, "list_runs", namespace="other")["runs"] == []
    (refuted,) = _tool(server, "list_runs", outcome="refuted")["runs"]
    assert refuted["experiment"] == "payments"


def test_list_runs_says_how_many_it_left_out(tmp_path: Path) -> None:
    for minutes in range(5):
        store(tmp_path / "reports", result(minutes=minutes))

    out = _tool(_server(tmp_path), "list_runs", limit=2)

    assert (len(out["runs"]), out["total"]) == (2, 5)


@pytest.mark.parametrize(
    "arguments",
    [
        {"since": "yesterday"},
        {"until": 5},
        {"limit": 0},
        {"limit": 1000},
        {"limit": True},
        {"limit": "3"},
        {"experiment": 7},
        {"outcome": "bad"},
        {"namspace": "shop"},
        {"since": "2026-12-21T11:00:00Z", "until": "2026-12-21T10:00:00Z"},
    ],
)
def test_list_runs_refuses_arguments_it_does_not_understand(
    tmp_path: Path, arguments: dict[str, Any]
) -> None:
    """An ignored filter would read as "nothing else ran"."""
    store(tmp_path / "reports", result())

    assert _tool(_server(tmp_path), "list_runs", **arguments)["_isError"] is True


def test_unreadable_reports_are_counted_not_hidden(tmp_path: Path) -> None:
    run = store(tmp_path / "reports", result())
    (tmp_path / "reports" / run / "report.json").write_text("{", encoding="utf-8")

    out = _tool(_server(tmp_path), "list_runs")

    assert (out["runs"], out["unreadable"]) == ([], 1)


def test_runs_of_two_clusters_can_be_told_apart_without_their_uids(tmp_path: Path) -> None:
    store(tmp_path / "reports", result(refuted=True, cluster_uid=UID_A))
    store(tmp_path / "reports", result(refuted=True, minutes=5, cluster_uid=UID_B))
    server = _server(tmp_path, reports_only=True)

    runs = _tool(server, "list_runs")["runs"]
    findings = _tool(server, "list_findings")["findings"]

    clusters = {r["cluster"] for r in runs}
    assert len(clusters) == 2
    assert {f["cluster"] for f in findings} == clusters
    assert UID_A not in json.dumps([runs, findings])


def test_findings_come_from_the_stored_runs_without_a_findings_file(tmp_path: Path) -> None:
    run = store(tmp_path / "reports", result(refuted=True, context="prod-admin"))

    out = _tool(_server(tmp_path), "list_findings")

    assert out["schemaVersion"] == 1
    assert {f["kind"] for f in out["findings"]} == {"refuted", "abort_tripped"}
    assert {f["latestReport"] for f in out["findings"]} == {run}
    assert "prod-admin" not in json.dumps(out)


def test_a_findings_file_is_used_where_there_is_one_and_loses_its_context(
    tmp_path: Path,
) -> None:
    store(tmp_path / "reports", result(refuted=True))
    other = record(result("from-file", refuted=True, context="prod-admin"))
    write_findings(derive_findings([other]), tmp_path / "findings")

    out = _tool(_server(tmp_path), "list_findings")

    assert {f["experiment"] for f in out["findings"]} == {"from-file"}
    assert "prod-admin" not in json.dumps(out)


def test_reports_only_offers_the_report_tools_and_refuses_the_rest(tmp_path: Path) -> None:
    server = _server(tmp_path, reports_only=True)
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert reply is not None
    tools = reply["result"]["tools"]

    assert {t["name"] for t in tools} == set(REPORT_TOOLS)
    assert set(REPORT_TOOLS) == {"list_runs", "list_findings", "get_report"}
    for tool in tools:
        assert tool["annotations"] == {"readOnlyHint": True, "destructiveHint": False}
    assert _tool(server, "validate", file="/etc/passwd")["_isError"] is True


def test_a_bucket_is_read_like_a_directory(tmp_path: Path) -> None:
    run = store(tmp_path / "bucket", result(refuted=True))
    server = _server(tmp_path, source=BucketLike(tmp_path / "bucket"), reports_only=True)
    experiment, name = run.split("/")

    assert _ids(_tool(server, "list_runs")) == [run]
    assert _tool(server, "list_findings")["findings"]
    report = _tool(server, "get_report", experiment=experiment, run=name)
    assert report["verdict"] == "refuted"
    assert "context" not in report
    missing = name.replace("2026", "2025")
    assert _tool(server, "get_report", experiment=experiment, run=missing)["_isError"] is True
    assert _tool(server, "get_report", experiment="..", run=name)["_isError"] is True


def test_a_store_that_cannot_be_read_is_an_error_not_an_empty_answer(tmp_path: Path) -> None:
    source = BucketLike(tmp_path / "bucket")
    source.broken = True
    server = _server(tmp_path, source=source, reports_only=True)

    for tool in ("list_runs", "list_findings"):
        out = _tool(server, tool)
        assert out["_isError"] is True
        assert "acme-chaos" not in json.dumps(out)


def test_an_old_answer_says_it_is_old(tmp_path: Path) -> None:
    store(tmp_path / "bucket", result())
    source = BucketLike(tmp_path / "bucket")
    server = _server(tmp_path, source=source, reports_only=True, refresh_seconds=0)
    assert _tool(server, "list_runs")["stale"] is False
    source.broken = True

    out = _tool(server, "list_runs")

    assert (len(out["runs"]), out["stale"]) == (1, True)


def test_a_run_without_an_end_counts_as_still_going(tmp_path: Path) -> None:
    run = result()
    path = tmp_path / "reports" / store(tmp_path / "reports", run) / "report.json"
    data = {**record(run), "status": "in_progress", "finishedAt": None}
    path.write_text(json.dumps(data), encoding="utf-8")
    later = (run.started_at + timedelta(hours=1)).isoformat()

    (listed,) = _tool(_server(tmp_path), "list_runs", since=later)["runs"]

    assert listed["outcome"] == "in-progress"
