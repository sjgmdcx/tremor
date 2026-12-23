from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tremor import cli
from tremor.chaos_studio import (
    ChaosStudioClient,
    ChaosStudioError,
    ChaosStudioWatch,
    parse_resource_id,
    send,
)
from tremor.report import render_markdown
from tremor.runner import RunResult, RunStatus, Verdict, run_experiment
from tremor.schema import parse_experiment

from .fake_chaos_studio import EXPERIMENT_ID, SCENARIO_ID, SUBSCRIPTION, FakeChaosStudio, Run
from .fakes import FakeClock, FakeProber

FIRST = "11111111-1111-1111-1111-111111111111"
OLD = "99999999-9999-9999-9999-999999999999"

#: Queued 20 seconds in, on by 50, over by 200. The experiment file watches for 30.
USUAL = [(20.0, "PreProcessingQueued"), (30.0, "WaitingToStart"), (50.0, "Running")]
SCENARIO = [(20.0, "Queued"), (30.0, "Preparing"), (50.0, "Running")]


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def azure(clock: FakeClock) -> FakeChaosStudio:
    return FakeChaosStudio(clock, runs=[Run(FIRST, [*USUAL, (200.0, "Success")])])


def _watch(
    azure: FakeChaosStudio, *, cancel: bool = False, wait: float = 600, url: str = ""
) -> ChaosStudioWatch:
    client = ChaosStudioClient(
        parse_resource_id(azure.base),
        lambda: "a-token",
        transport=azure,
        **({"management_url": url} if url else {}),
    )
    return ChaosStudioWatch(
        client,
        cancel_on_abort=cancel,
        poll_seconds=10,
        wait_seconds=wait,
        settle_seconds=60,
        sleep=azure.clock.sleep,
        clock=azure.clock,
    )


def _run(valid_yaml: str, azure: FakeChaosStudio, prober: Any = None, **kwargs: Any) -> RunResult:
    return run_experiment(
        parse_experiment(valid_yaml),
        None,
        prober=prober or FakeProber(),
        observe=True,
        external=_watch(azure, **kwargs),
        sleep=azure.clock.sleep,
        clock=azure.clock,
    )


def _failing(*outcomes: bool) -> FakeProber:
    return FakeProber(script={"demo-responds": list(outcomes)})


# --- naming the experiment -------------------------------------------------------------


def test_reads_an_experiment_and_a_scenario_id() -> None:
    assert parse_resource_id(EXPERIMENT_ID).name == "demo-shutdown"
    assert parse_resource_id(SCENARIO_ID).name == "zone-down"
    # Azure ids are not case sensitive, and copies often carry a trailing slash.
    assert parse_resource_id(EXPERIMENT_ID.lower() + "/").name == "demo-shutdown"


@pytest.mark.parametrize(
    "bad",
    [
        "demo-shutdown",
        EXPERIMENT_ID.replace(SUBSCRIPTION, "not-a-uuid"),
        EXPERIMENT_ID + "/executions/" + FIRST,
        EXPERIMENT_ID.replace("Microsoft.Chaos", "Microsoft.Compute"),
        EXPERIMENT_ID + "?api-version=1",
        EXPERIMENT_ID.replace("demo-shutdown", ".."),
        EXPERIMENT_ID.replace("demo-rg", "."),
        SCENARIO_ID.rsplit("/", 2)[0],
        "https://management.azure.com" + EXPERIMENT_ID,
    ],
)
def test_refuses_what_is_not_an_experiment_or_scenario_id(bad: str) -> None:
    with pytest.raises(ChaosStudioError, match="resource id"):
        parse_resource_id(bad)


# --- waiting for the execution ---------------------------------------------------------


@pytest.mark.parametrize("scenario", [False, True])
def test_checks_steady_state_first_then_watches_once_the_execution_runs(
    valid_yaml: str, clock: FakeClock, scenario: bool
) -> None:
    timeline = [*(SCENARIO if scenario else USUAL), (200.0, "Succeeded")]
    azure = FakeChaosStudio(clock, runs=[Run(FIRST, timeline)], scenario=scenario)

    result = _run(valid_yaml, azure)

    assert result.verdict is Verdict.HELD
    assert result.status is RunStatus.COMPLETED
    at = {p: [r.elapsed_seconds for r in result.probe_results if r.phase == p] for p in
          ("before", "during", "after")}  # fmt: skip
    assert max(at["before"]) < 20
    assert min(at["during"]) >= 50
    assert azure.cancelled == []
    assert result.external_run is not None
    assert result.external_run.tool == "Azure Chaos Studio"
    assert result.external_run.name == azure.base.rsplit("/", 1)[-1]
    assert result.external_run.run == FIRST
    assert result.external_run.status == "Running"
    assert result.external_run.started_at == "2026-12-23T12:00:00.1234567Z"
    assert all(h["Authorization"] == "Bearer a-token" for h in azure.headers)


def test_earlier_executions_are_not_mistaken_for_the_new_one(
    valid_yaml: str, azure: FakeChaosStudio
) -> None:
    azure.runs = [
        Run(OLD, [(0.0, "failed")]),
        # Not a status Tremor knows, but it has a stop time.
        Run("22222222-2222-2222-2222-222222222222", [(0.0, "Exploded")]),
        *azure.runs,
    ]
    azure.page_size = 1

    result = _run(valid_yaml, azure)

    assert result.verdict is Verdict.HELD
    assert result.external_run is not None
    assert result.external_run.run == FIRST


def test_an_execution_already_queued_is_the_one_to_watch(valid_yaml: str, clock: FakeClock) -> None:
    azure = FakeChaosStudio(clock, runs=[Run(FIRST, [(0.0, "WaitingToStart"), (15.0, "Running")])])

    assert _run(valid_yaml, azure).verdict is Verdict.HELD


def test_refuses_an_execution_that_is_already_running(valid_yaml: str, clock: FakeClock) -> None:
    azure = FakeChaosStudio(clock, runs=[Run(FIRST, [(0.0, "Running")])])
    prober = FakeProber()

    result = _run(valid_yaml, azure, prober, cancel=True)

    assert result.status is RunStatus.FAILED
    assert result.verdict is Verdict.INCONCLUSIVE
    assert "already" in (result.error or "")
    # It is someone else's execution, never watched, so it is left alone.
    assert azure.cancelled == []


def test_gives_up_when_nothing_starts_in_time(valid_yaml: str, clock: FakeClock) -> None:
    result = _run(valid_yaml, FakeChaosStudio(clock), wait=100)

    assert result.verdict is Verdict.INCONCLUSIVE
    assert "100" in (result.error or "")
    assert not [r for r in result.probe_results if r.phase == "during"]
    assert 100 <= clock.now < 120


def test_two_new_executions_at_once_cannot_be_told_apart(
    valid_yaml: str, azure: FakeChaosStudio
) -> None:
    azure.runs.append(Run(OLD, list(USUAL)))

    result = _run(valid_yaml, azure, cancel=True)

    assert result.verdict is Verdict.INCONCLUSIVE
    assert "more than one" in (result.error or "")
    assert azure.cancelled == []


def test_an_execution_that_ends_before_it_runs_proves_nothing(
    valid_yaml: str, clock: FakeClock
) -> None:
    azure = FakeChaosStudio(
        clock, runs=[Run(FIRST, [(20.0, "PreProcessingQueued"), (30.0, "Failed")])]
    )

    result = _run(valid_yaml, azure, cancel=True)

    assert result.verdict is Verdict.INCONCLUSIVE
    assert "Failed" in (result.error or "")
    assert azure.cancelled == []


# --- abort -----------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", [False, True])
def test_a_tripped_abort_condition_cancels_the_execution_at_once(
    valid_yaml: str, clock: FakeClock, scenario: bool
) -> None:
    azure = FakeChaosStudio(
        clock, runs=[Run(FIRST, SCENARIO if scenario else USUAL)], scenario=scenario
    )

    result = _run(valid_yaml, azure, _failing(True, False, False, True), cancel=True)

    assert result.status is RunStatus.ABORTED
    assert result.abort_cause == "probe"
    assert result.verdict is Verdict.REFUTED
    [(at, name)] = azure.cancelled
    assert name == FIRST
    assert 50 <= at < 65  # the second failed check, not the end of the 30 seconds
    after = [r.elapsed_seconds for r in result.probe_results if r.phase == "after"]
    assert min(after) >= at + 20  # once Azure said it was cancelled
    assert result.external_run is not None
    assert result.external_run.status.lower() in {"cancelled", "canceled"}
    assert result.halt_note is not None
    assert "it is now cancel" in result.halt_note.lower()


def test_without_the_flag_nothing_is_cancelled(valid_yaml: str, azure: FakeChaosStudio) -> None:
    result = _run(valid_yaml, azure, _failing(True, False, False, True))

    assert result.verdict is Verdict.REFUTED
    assert result.status is RunStatus.COMPLETED
    assert azure.cancelled == []


def test_an_interrupted_watch_cancels_without_waiting(
    valid_yaml: str, azure: FakeChaosStudio
) -> None:
    def sleep(seconds: float) -> None:
        azure.clock.sleep(seconds)
        if azure.clock.now >= 55 and not azure.cancelled:
            raise KeyboardInterrupt

    result = run_experiment(
        parse_experiment(valid_yaml),
        None,
        prober=FakeProber(),
        observe=True,
        external=_watch(azure, cancel=True),
        sleep=sleep,
        clock=azure.clock,
    )

    assert result.abort_cause == "interrupted"
    assert result.verdict is Verdict.INCONCLUSIVE
    assert [name for _, name in azure.cancelled] == [FIRST]
    assert azure.clock.now < 60


def test_an_unsteady_start_cancels_an_execution_that_is_still_queued(
    valid_yaml: str, clock: FakeClock
) -> None:
    azure = FakeChaosStudio(clock, runs=[Run(FIRST, [(0.0, "WaitingToStart"), (60.0, "Running")])])

    result = _run(valid_yaml, azure, _failing(False), cancel=True)

    assert result.status is RunStatus.NOT_STEADY
    assert result.verdict is Verdict.INCONCLUSIVE
    assert [name for _, name in azure.cancelled] == [FIRST]
    assert "no fault injected" not in (result.error or "")


def test_a_cancel_is_tried_again_when_azure_is_busy(
    valid_yaml: str, azure: FakeChaosStudio
) -> None:
    azure.cancel_trouble = [
        (429, {"error": {"code": "TooManyRequests", "message": "slow"}}, {"retry-after": "3"}),
        ChaosStudioError("could not reach Azure: reset", transient=True),
    ]

    result = _run(valid_yaml, azure, _failing(True, False, False, True), cancel=True)

    assert [name for _, name in azure.cancelled] == [FIRST]
    assert result.verdict is Verdict.REFUTED


def test_a_cancel_that_fails_says_the_fault_may_still_be_on(
    valid_yaml: str, azure: FakeChaosStudio
) -> None:
    refused = {"error": {"code": "AuthorizationFailed", "message": "no cancel/action"}}
    azure.cancel_trouble = [(403, refused, {})] * 9

    result = _run(valid_yaml, azure, _failing(True, False, False, True), cancel=True)

    assert result.verdict is Verdict.REFUTED
    assert result.halt_note is not None
    assert "halt failed" in result.halt_note
    assert "AuthorizationFailed" in result.halt_note
    assert "may still be" in result.halt_note


def test_an_execution_that_is_over_is_not_cancelled_again(
    valid_yaml: str, clock: FakeClock
) -> None:
    # The classic cancel names the experiment, not the execution, so it could hit a later one.
    azure = FakeChaosStudio(clock, runs=[Run(FIRST, [*USUAL, (51.0, "Success")])])

    result = _run(valid_yaml, azure, _failing(True, False, False, True), cancel=True)

    assert result.verdict is Verdict.REFUTED
    assert azure.cancelled == []


# --- what the execution came to --------------------------------------------------------


@pytest.mark.parametrize("status", ["failed", "Cancelled", "PartiallySucceeded", "Mystery"])
def test_held_needs_an_execution_that_worked(
    valid_yaml: str, clock: FakeClock, status: str
) -> None:
    azure = FakeChaosStudio(clock, runs=[Run(FIRST, [*USUAL, (60.0, status)])])

    result = _run(valid_yaml, azure)

    assert result.verdict is Verdict.INCONCLUSIVE
    assert status in (result.error or "")


def test_a_refutation_stands_even_if_the_execution_failed(
    valid_yaml: str, clock: FakeClock
) -> None:
    azure = FakeChaosStudio(clock, runs=[Run(FIRST, [*USUAL, (60.0, "failed")])])

    result = _run(valid_yaml, azure, _failing(True, False, False, True))

    assert result.verdict is Verdict.REFUTED
    assert result.external_run is not None
    assert result.external_run.status == "failed"


def test_waits_for_a_scenario_that_is_cleaning_up(valid_yaml: str, clock: FakeClock) -> None:
    timeline = [*SCENARIO, (70.0, "CleaningUp"), (110.0, "Succeeded")]
    azure = FakeChaosStudio(clock, runs=[Run(FIRST, timeline)], scenario=True)

    result = _run(valid_yaml, azure)

    assert result.verdict is Verdict.HELD
    assert result.external_run is not None
    assert result.external_run.status == "Succeeded"
    assert min(r.elapsed_seconds for r in result.probe_results if r.phase == "after") >= 110


# --- talking to Azure ------------------------------------------------------------------


def test_a_passing_error_does_not_end_the_watch(valid_yaml: str, azure: FakeChaosStudio) -> None:
    busy: Any = (503, {"error": {"code": "ServerBusy", "message": "later"}}, {})
    azure.trouble = [None, busy, ChaosStudioError("could not reach Azure: reset", transient=True)]

    assert _run(valid_yaml, azure).verdict is Verdict.HELD


def test_a_refusal_ends_it_with_what_azure_said(valid_yaml: str, azure: FakeChaosStudio) -> None:
    azure.trouble = [(403, {"error": {"code": "AuthorizationFailed", "message": "no read"}}, {})]

    result = _run(valid_yaml, azure)

    assert result.status is RunStatus.FAILED
    assert "AuthorizationFailed" in (result.error or "")
    assert len(azure.requests) == 1


def test_the_token_never_follows_a_link_to_another_host(
    valid_yaml: str, azure: FakeChaosStudio
) -> None:
    azure.runs = [Run(f"old-{n}", [(0.0, "success")]) for n in range(3)]
    azure.page_size = 1
    azure.next_link_host = "https://management.azure.com.evil.example"

    result = _run(valid_yaml, azure)

    assert result.status is RunStatus.FAILED
    assert "nextLink" in (result.error or "")
    assert len(azure.requests) == 1


def test_another_azure_cloud_has_its_own_address(valid_yaml: str, azure: FakeChaosStudio) -> None:
    azure.next_link_host = "https://management.example.net"

    assert _run(valid_yaml, azure, url="https://management.example.net/").verdict is Verdict.HELD


@pytest.mark.parametrize(
    "url", ["http://management.azure.com", "https://user@host", "https://host/path", "host"]
)
def test_the_address_must_be_a_plain_https_origin(url: str) -> None:
    with pytest.raises(ChaosStudioError, match="https"):
        ChaosStudioClient(parse_resource_id(EXPERIMENT_ID), lambda: "t", management_url=url)


def test_the_transport_keeps_errors_and_follows_no_redirect() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            moved = self.path == "/moved"
            self.send_response(302 if moved else 429)
            self.send_header("Location", "/elsewhere")
            self.send_header("Retry-After", "7")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        status, headers, body = send("GET", f"{base}/busy", {}, None)
        assert (status, headers["retry-after"], body) == (429, "7", b"{}")
        assert send("GET", f"{base}/moved", {}, None)[0] == 302
    finally:
        server.shutdown()
        server.server_close()
    with pytest.raises(ChaosStudioError, match="could not reach Azure") as caught:
        send("GET", f"{base}/busy", {}, None)
    assert caught.value.transient


# --- the report and the command --------------------------------------------------------


def test_the_report_names_the_execution_and_does_not_deny_the_abort(
    valid_yaml: str, azure: FakeChaosStudio
) -> None:
    text = render_markdown(_run(valid_yaml, azure, _failing(True, False, False, True), cancel=True))

    assert "Azure Chaos Studio" in text
    assert FIRST in text
    assert "did not abort" not in text
    assert SUBSCRIPTION not in text


def _cli(
    monkeypatch: pytest.MonkeyPatch,
    azure: FakeChaosStudio,
    prober: FakeProber,
    file: Path,
    *flags: str,
) -> int:
    monkeypatch.setattr(cli, "_sleep", azure.clock.sleep)
    monkeypatch.setattr(cli, "_clock", azure.clock)
    monkeypatch.setattr(cli, "build_prober", lambda *_: prober)
    monkeypatch.setattr("tremor.chaos_studio.azure_token", lambda url: lambda: "a-token")
    monkeypatch.setattr("tremor.chaos_studio.send", azure)
    return cli.main(
        [
            *("chaos-studio", str(file), "--resource-id", azure.base),
            *("--report-dir", str(file.parent / "reports"), *flags),
        ]
    )


def _report(file: Path) -> dict[str, Any]:
    [path] = (file.parent / "reports").glob("*/*/report.json")
    found: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return found


def test_the_command_watches_and_writes_a_report(
    monkeypatch: pytest.MonkeyPatch,
    azure: FakeChaosStudio,
    experiment_file: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _cli(monkeypatch, azure, FakeProber(), experiment_file) == 0

    report = _report(experiment_file)
    assert report["verdict"] == "held"
    assert report["engine"] == "external"
    assert report["blastRadiusEnforced"] is False
    assert report["startedBy"] == f"azure-chaos-studio:demo-shutdown/{FIRST}"
    assert report["externalRun"]["run"] == FIRST
    assert SUBSCRIPTION not in json.dumps(report)
    out = capsys.readouterr()
    assert "held" in out.out
    assert "start the Chaos Studio experiment now" in out.err


def test_the_command_cancels_on_abort(
    monkeypatch: pytest.MonkeyPatch, azure: FakeChaosStudio, experiment_file: Path
) -> None:
    prober = _failing(True, False, False, True)

    assert _cli(monkeypatch, azure, prober, experiment_file, "--cancel-on-abort") == 1

    assert [name for _, name in azure.cancelled] == [FIRST]
    assert _report(experiment_file)["status"] == "aborted"


def test_cancel_on_abort_needs_an_abort_condition(
    monkeypatch: pytest.MonkeyPatch,
    azure: FakeChaosStudio,
    tmp_path: Path,
    valid_yaml: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    file = tmp_path / "no-abort.yaml"
    head, tail = valid_yaml.split("abortConditions:")
    file.write_text(head + tail[tail.index("duration:") :], encoding="utf-8")

    assert _cli(monkeypatch, azure, FakeProber(), file, "--cancel-on-abort") == 2

    assert "abortConditions" in capsys.readouterr().err
    assert azure.requests == []


@pytest.mark.parametrize(
    "flags", [("--poll-seconds", "1"), ("--wait-seconds", "0"), ("--management-url", "http://x")]
)
def test_the_command_refuses_unusable_settings(
    monkeypatch: pytest.MonkeyPatch,
    azure: FakeChaosStudio,
    experiment_file: Path,
    flags: tuple[str, str],
) -> None:
    assert _cli(monkeypatch, azure, FakeProber(), experiment_file, *flags) == 2
    assert azure.requests == []


def test_says_what_to_install_without_the_azure_library(
    monkeypatch: pytest.MonkeyPatch, experiment_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing(name: str) -> Any:
        raise ModuleNotFoundError(name)

    monkeypatch.setattr("tremor.chaos_studio.importlib.import_module", missing)

    code = cli.main(["chaos-studio", str(experiment_file), "--resource-id", EXPERIMENT_ID])

    assert code == 2
    assert "azure-identity" in capsys.readouterr().err
