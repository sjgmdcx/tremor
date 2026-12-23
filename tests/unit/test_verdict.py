"""The verdict of an in-cluster run: published by its Job, judged and served by the runner."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from tremor.runner import ProbeResult, Verdict, run_experiment
from tremor.schema import parse_experiment
from tremor.verdict import (
    STALE_SECONDS,
    ConfigMapVerdictStore,
    LiveVerdict,
    VerdictConfigError,
    VerdictFeed,
    judge,
    read_tokens,
    serve_verdicts,
)

from .fakes import FakeApiException, FakeClock, FakeEngine, FakeProber
from .verdict_fakes import FakeVerdictStore

NOW = datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc)
NAME = "demo"
TOKEN = "t" * 32
OTHER = "o" * 32


def _ts(seconds_ago: float) -> str:
    return (NOW - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _store(status: dict[str, Any] | None = None) -> FakeVerdictStore:
    store = FakeVerdictStore()
    store.cluster.add_experiment({"metadata": {"name": NAME}, "status": status or {}})
    return store


def _running(phase: str = "Running") -> dict[str, Any]:
    run = {"approval": "a1", "job": "job-1", "phase": phase, "startedAt": _ts(60)}
    return {"phase": "Running", "lastRun": run}


def _finished(verdict: str | None, ago: float = 60, phase: str = "Completed") -> dict[str, Any]:
    run = {
        "approval": "a1",
        "job": "job-1",
        "phase": phase,
        "runId": "r1",
        "startedAt": _ts(ago + 60),
        "finishedAt": _ts(ago),
    }
    return {"lastRun": {**run, "verdict": verdict} if verdict else run}


def _live(
    verdict: str, ago: float = 1, job: str = "job-1", steady: bool | None = None
) -> LiveVerdict:
    return LiveVerdict(
        experiment=NAME,
        job=job,
        run_id="r1",
        verdict=verdict,
        at=NOW - timedelta(seconds=ago),
        steady=steady,
    )


def _verdict(store: FakeVerdictStore, **kw: Any) -> tuple[int, str]:
    answer = judge(store, NAME, now=NOW, **kw)
    return answer.code, answer.body["verdict"]


# --- judging --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (_finished("held"), (200, "held")),
        (_finished("refuted"), (503, "refuted")),
        (_finished("inconclusive"), (503, "inconclusive")),
        (_finished(None, phase="Failed"), (503, "failed")),
        (_finished(None, phase="Refused"), (503, "refused")),
        (_finished(None, phase="Missed"), (503, "refused")),
        (_finished("splendid"), (503, "unknown")),
        ({}, (503, "none")),
    ],
)
def test_only_held_passes_once_a_run_is_over(
    status: dict[str, Any], expected: tuple[int, str]
) -> None:
    assert _verdict(_store(status)) == expected


def test_an_unknown_experiment_is_not_found() -> None:
    assert judge(_store(), "other", now=NOW).code == 404


def test_an_old_verdict_says_nothing_about_now() -> None:
    assert _verdict(_store(_finished("held", ago=3599))) == (200, "held")
    assert _verdict(_store(_finished("held", ago=3601))) == (503, "none")
    assert _verdict(_store(_finished("held", ago=60)), max_age=30) == (503, "none")
    assert _verdict(_store(_finished("held", ago=7200)), max_age=86400) == (200, "held")


def test_a_run_passes_only_while_its_job_says_it_is_watching() -> None:
    store = _store(_running())
    assert _verdict(store) == (503, "starting")
    store.live[NAME] = _live("running")
    assert _verdict(store) == (200, "running")
    store.live[NAME] = _live("running", ago=STALE_SECONDS + 1)
    assert _verdict(store) == (503, "unknown")


def test_a_refutation_shows_before_the_run_is_over() -> None:
    store = _store(_running())
    store.live[NAME] = _live("refuted")
    assert _verdict(store) == (503, "refuted")
    # It stands however long the restore takes.
    store.live[NAME] = _live("refuted", ago=600)
    assert _verdict(store) == (503, "refuted")


def test_a_finished_job_is_believed_before_the_runner_records_it() -> None:
    store = _store(_running())
    store.live[NAME] = _live("held", ago=40)
    assert _verdict(store) == (200, "held")
    # Not for ever, if no runner comes to record it.
    store.live[NAME] = _live("held", ago=3601)
    assert _verdict(store) == (503, "none")


def test_an_earlier_runs_record_does_not_count_for_this_one() -> None:
    store = _store(_running("Starting"))
    store.live[NAME] = _live("held", job="job-0")
    assert _verdict(store) == (503, "starting")


def test_the_recorded_status_wins_over_the_jobs_own_record() -> None:
    store = _store(_finished("refuted"))
    store.live[NAME] = _live("held")
    assert _verdict(store) == (503, "refuted")


def test_a_later_refusal_hides_an_earlier_held() -> None:
    status = _finished("held", ago=600)
    status["lastRefusal"] = {"approval": "a2", "at": _ts(30), "message": "freeze"}
    assert _verdict(_store(status)) == (503, "refused")
    status["lastRefusal"]["at"] = _ts(5000)
    assert _verdict(_store(status)) == (200, "held")


def test_a_time_missed_during_a_run_does_not_hide_the_run() -> None:
    status = _running()
    status["lastRefusal"] = {"approval": "a1", "at": _ts(10), "message": "missed"}
    store = _store(status)
    store.live[NAME] = _live("running")
    assert _verdict(store) == (200, "running")


def test_requiring_held_does_not_pass_a_run_in_progress() -> None:
    store = _store(_running())
    store.live[NAME] = _live("running")
    assert _verdict(store, require="held") == (503, "running")
    assert _verdict(_store(_finished("held")), require="held") == (200, "held")


def test_requiring_running_passes_only_while_somebody_is_watching() -> None:
    """For a tool that injects its own fault: a watch that is over protects nothing."""
    store = _store(_running())
    assert _verdict(store, require="running") == (503, "starting")
    store.live[NAME] = _live("starting")
    assert _verdict(store, require="running") == (503, "starting")
    store.live[NAME] = _live("running")
    assert _verdict(store, require="running") == (200, "running")
    store.live[NAME] = _live("held")
    assert _verdict(store, require="running") == (503, "held")
    assert _verdict(_store(_finished("held")), require="running") == (503, "held")


def test_requiring_steady_asks_about_now_and_not_about_the_whole_run() -> None:
    """For a tool that injects one fault after another and scores each by the same check."""
    store = _store(_running())
    assert _verdict(store, require="steady") == (503, "starting")
    store.live[NAME] = _live("running", steady=True)
    assert _verdict(store, require="steady") == (200, "running")
    store.live[NAME] = _live("refuted", steady=False)
    assert _verdict(store, require="steady") == (503, "refuted")
    # The app came back. The run stays refuted, and the next fault starts from a pass.
    store.live[NAME] = _live("refuted", steady=True)
    answer = judge(store, NAME, now=NOW, require="steady")
    assert (answer.code, answer.body["verdict"], answer.body["steady"]) == (200, "refuted", True)
    assert _verdict(store) == (503, "refuted")
    assert _verdict(store, require="running") == (503, "refuted")


@pytest.mark.parametrize(
    "live",
    [
        _live("starting", steady=True),
        _live("running"),  # a Job from before this option existed
        _live("running", ago=STALE_SECONDS + 1, steady=True),
        _live("refuted", ago=STALE_SECONDS + 1, steady=True),
        _live("inconclusive", steady=True),  # the kill switch
        _live("held", steady=True),
        _live("running", job="job-0", steady=True),
    ],
)
def test_steady_needs_a_job_that_is_watching(live: LiveVerdict) -> None:
    store = _store(_running())
    store.live[NAME] = live
    answer = judge(store, NAME, now=NOW, require="steady")
    assert answer.code == 503
    assert "steady" not in answer.body


def test_steady_never_passes_once_the_run_is_over() -> None:
    store = _store(_finished("held"))
    store.live[NAME] = _live("held", steady=True)
    assert _verdict(store, require="steady") == (503, "held")


def _approve(store: FakeVerdictStore, name: str, status: dict[str, Any], of: str = NAME) -> None:
    store.cluster.add_approval(
        {"metadata": {"name": name}, "spec": {"experiment": of}, "status": status}
    )


def test_naming_the_approval_never_answers_for_another_run() -> None:
    store = _store(_finished("held"))
    _approve(store, "a1", _finished("held")["lastRun"])
    _approve(store, "a2", {"phase": "Waiting"})
    _approve(store, "a3", {"phase": "Refused", "finishedAt": _ts(5)})
    _approve(store, "b1", _finished("held")["lastRun"], of="another")
    assert _verdict(store, approval="a1") == (200, "held")
    assert _verdict(store, approval="a2") == (503, "none")
    assert _verdict(store, approval="a3") == (503, "refused")
    assert judge(store, NAME, now=NOW, approval="b1").code == 404
    assert judge(store, NAME, now=NOW, approval="nope").code == 404


def test_a_schedules_approval_answers_for_its_latest_run() -> None:
    store = _store()
    runs = [_finished("refuted")["lastRun"], _finished("held", ago=900)["lastRun"]]
    _approve(store, "s1", {"phase": "Scheduled", "runs": runs})
    assert _verdict(store, approval="s1") == (503, "refuted")


def test_the_answer_says_which_run_but_not_what_it_saw() -> None:
    status = _finished("refuted")
    status["lastRun"]["message"] = "http://internal.example failed"
    body = judge(_store(status), NAME, now=NOW).body
    assert body == {
        "verdict": "refuted",
        "experiment": NAME,
        "approval": "a1",
        "runId": "r1",
        "startedAt": _ts(120),
        "finishedAt": _ts(60),
    }


# --- the run Job's side ---------------------------------------------------------------


def _run(valid_yaml: str, script: dict[str, list[bool]]) -> tuple[Any, FakeVerdictStore]:
    store = FakeVerdictStore()
    exp = parse_experiment(valid_yaml)
    feed = VerdictFeed(store, exp, job="job-1", owner_uid="uid-1")
    clock = FakeClock()

    def sleep(seconds: float) -> None:
        time.sleep(0.002)  # lets the feed's thread see each state
        clock.sleep(seconds)

    feed.start("r1")
    result = run_experiment(
        exp,
        FakeEngine(),
        prober=FakeProber(script=script),
        observers=[feed],
        on_result=feed.probe,
        sleep=sleep,
        clock=clock,
    )
    feed.finish(result.verdict.value)
    assert feed.close() is None
    return result, store


def test_a_held_run_is_running_then_held(valid_yaml: str) -> None:
    result, store = _run(valid_yaml, {})
    assert result.verdict is Verdict.HELD
    assert store.history == ["running", "held"]
    assert store.owners == {"demo-survives-pod-loss": "uid-1"}
    assert store.live["demo-survives-pod-loss"].job == "job-1"


def test_an_abort_is_published_as_a_refutation_before_the_restore(valid_yaml: str) -> None:
    seen: list[str] = []
    store = FakeVerdictStore()
    exp = parse_experiment(valid_yaml)
    feed = VerdictFeed(store, exp, job="job-1", owner_uid="uid-1")
    clock = FakeClock()

    class Engine(FakeEngine):
        def restore(self, *args: Any, **kw: Any) -> Any:
            seen.append(feed.verdict)
            return super().restore(*args, **kw)

    feed.start("r1")
    result = run_experiment(
        exp,
        Engine(),
        prober=FakeProber(script={"demo-responds": [True, False]}),
        observers=[feed],
        on_result=feed.probe,
        sleep=clock.sleep,
        clock=clock,
    )
    feed.finish(result.verdict.value)
    feed.close()
    assert seen == ["refuted"]
    assert result.verdict is Verdict.REFUTED


def test_a_run_stopped_early_for_another_reason_stops_passing_at_once(valid_yaml: str) -> None:
    feed = VerdictFeed(
        FakeVerdictStore(), parse_experiment(valid_yaml), job="job-1", owner_uid="uid-1"
    )
    feed.phase("hold")
    assert feed.verdict == "running"
    feed.phase("halt")
    assert feed.verdict == "inconclusive"


def test_a_failed_first_check_is_not_called_a_refutation(valid_yaml: str) -> None:
    result, store = _run(valid_yaml, {"demo-responds": [False]})
    assert result.verdict is Verdict.INCONCLUSIVE
    assert store.history == ["running", "inconclusive"]


def test_the_feed_says_whether_every_probe_passed_its_latest_check(valid_yaml: str) -> None:
    store = FakeVerdictStore()
    exp = parse_experiment(valid_yaml)
    name = exp.metadata.name
    probes = [p.name for p in exp.steady_state.probes]
    feed = VerdictFeed(store, exp, job="job-1", owner_uid="uid-1")

    def check(probe: str, ok: bool) -> None:
        feed.probe(
            ProbeResult(
                name=probe, type="http", phase="during", ok=ok, detail="", at=NOW, elapsed_seconds=1
            )
        )

    feed.start("r1")
    for probe in probes[:-1]:
        check(probe, True)
    _until(lambda: name in store.live)
    assert store.live[name].steady is False  # one has not been checked yet
    check(probes[-1], True)
    # Published at once, not at the next beat.
    _until(lambda: store.live[name].steady is True)
    for _ in range(3):
        check(probes[0], False)
    _until(lambda: (store.live[name].verdict, store.live[name].steady) == ("refuted", False))
    check(probes[0], True)
    _until(lambda: (store.live[name].verdict, store.live[name].steady) == ("refuted", True))
    # Nobody watches after this, so there is no "now" to answer for.
    feed.finish("refuted")
    feed.close()
    assert store.live[name].steady is None


def test_the_feed_beats_while_nothing_changes(valid_yaml: str) -> None:
    store = FakeVerdictStore()
    exp = parse_experiment(valid_yaml)
    feed = VerdictFeed(store, exp, job="job-1", owner_uid="uid-1", beat_seconds=0.01)
    feed.start("r1")
    name = exp.metadata.name
    _until(lambda: name in store.live)
    first = store.live[name].at
    _until(lambda: store.live[name].at > first)
    feed.finish("held")
    feed.close()


def test_an_unreachable_api_server_never_disturbs_the_run(valid_yaml: str) -> None:
    store = FakeVerdictStore()
    store.fail = True
    feed = VerdictFeed(store, parse_experiment(valid_yaml), job="j", owner_uid="u")
    feed.start("r1")
    feed.phase("steady-state")
    feed.finish("held")
    problem = feed.close(timeout=0.2)
    assert problem is not None
    assert "API server unavailable" in problem


def _until(true: Any) -> None:
    deadline = time.monotonic() + 5
    while not true():
        assert time.monotonic() < deadline
        time.sleep(0.005)


# --- where the live verdict is kept ---------------------------------------------------


class _Core:
    def __init__(self) -> None:
        self.maps: dict[str, dict[str, Any]] = {}

    def patch_namespaced_config_map(self, name: str, ns: str, body: Any, **kw: Any) -> None:
        if name not in self.maps:
            raise FakeApiException(404)
        self.maps[name] = body

    def create_namespaced_config_map(self, ns: str, body: Any, **kw: Any) -> None:
        self.maps[body["metadata"]["name"]] = body

    def read_namespaced_config_map(self, name: str, ns: str, **kw: Any) -> Any:
        if name not in self.maps:
            raise FakeApiException(404)
        return type("CM", (), {"data": self.maps[name]["data"]})


def test_each_experiment_has_one_config_map_that_goes_with_it() -> None:
    core = _Core()
    store = ConfigMapVerdictStore(None, core, "tremor-system")
    assert store.read_live(NAME) is None
    store.write_live(_live("running"), "uid-1")
    store.write_live(_live("held"), "uid-1")
    (body,) = core.maps.values()
    (owner,) = body["metadata"]["ownerReferences"]
    assert (owner["kind"], owner["name"], owner["uid"]) == ("Experiment", NAME, "uid-1")
    assert store.read_live(NAME) == _live("held")
    for steady in (True, False, None):  # a patch leaves out nothing that an earlier one set
        store.write_live(_live("running", steady=steady), "uid-1")
        assert store.read_live(NAME) == _live("running", steady=steady)


def test_a_record_that_makes_no_sense_is_not_believed() -> None:
    core = _Core()
    store = ConfigMapVerdictStore(None, core, "tremor-system")
    store.write_live(_live("held"), "uid-1")
    (body,) = core.maps.values()
    body["data"]["at"] = "yesterday"
    assert store.read_live(NAME) is None


# --- the endpoint ---------------------------------------------------------------------


@pytest.mark.parametrize("value", ["", "  ", "short", f"{TOKEN} short", "é" * 40])
def test_weak_or_missing_tokens_are_refused(value: str) -> None:
    with pytest.raises(VerdictConfigError) as err:
        read_tokens({"TREMOR_VERDICT_TOKEN": value})
    assert "TREMOR_VERDICT_TOKEN" in str(err.value)
    assert "short" not in str(err.value)


def test_several_tokens_let_one_be_replaced() -> None:
    assert read_tokens({"TREMOR_VERDICT_TOKEN": f"{TOKEN}\n{OTHER}\n"}) == (TOKEN, OTHER)


@pytest.fixture
def store() -> FakeVerdictStore:
    # The server reads the real clock.
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    status = _finished("held")
    status["lastRun"].update(startedAt=now, finishedAt=now)
    return _store(status)


@pytest.fixture
def url(store: FakeVerdictStore) -> Iterator[str]:
    server = serve_verdicts(store, 0, (TOKEN, OTHER), bind="127.0.0.1")
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def _get(url: str, authorization: str | None = f"Bearer {TOKEN}") -> tuple[int, Any, Any]:
    headers = {"Authorization": authorization} if authorization else {}
    request = urllib.request.Request(url, headers=headers)  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read()), resp.headers
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read()), exc.headers


def test_a_poll_with_a_token_gets_the_verdict(url: str) -> None:
    for token in (TOKEN, OTHER):
        code, body, headers = _get(f"{url}/verdict/{NAME}", f"Bearer {token}")
        assert (code, body["verdict"]) == (200, "held")
        assert headers["Cache-Control"] == "no-store"
        assert headers["Content-Type"] == "application/json"


@pytest.mark.parametrize(
    "authorization", [None, "", "Bearer", "Bearer wrong", f"Basic {TOKEN}", f"Bearer {TOKEN}x"]
)
def test_without_a_token_nothing_is_read_or_said(
    url: str, store: FakeVerdictStore, authorization: str | None
) -> None:
    for path in (f"/verdict/{NAME}", "/verdict/other", "/elsewhere"):
        code, body, headers = _get(url + path, authorization)
        assert (code, body) == (401, {"error": "unauthorized"})
        assert headers["WWW-Authenticate"] == "Bearer"
    assert store.reads == 0


def test_a_token_in_the_url_does_not_count(url: str) -> None:
    assert _get(f"{url}/verdict/{NAME}?token={TOKEN}", None)[0] == 401


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ("/verdict/other", 404),
        ("/verdict", 404),
        ("/verdict/", 404),
        ("/verdict/a/b", 404),
        ("/verdict/..%2F", 404),
        ("/", 404),
        (f"/verdict/{NAME}?require=held&maxAge=600", 200),
        (f"/verdict/{NAME}?require=running", 503),
        (f"/verdict/{NAME}?require=steady", 503),
        (f"/verdict/{NAME}?require=steady&maxAge=600", 503),
        (f"/verdict/{NAME}?require=running&require=held", 400),
        (f"/verdict/{NAME}?requires=held", 400),
        (f"/verdict/{NAME}?require=passed", 400),
        (f"/verdict/{NAME}?maxAge=soon", 400),
        (f"/verdict/{NAME}?maxAge=0", 400),
        (f"/verdict/{NAME}?maxAge=60&maxAge=90000", 400),
        (f"/verdict/{NAME}?approval=../x", 400),
        (f"/verdict/{NAME}?approval=", 400),
    ],
)
def test_a_mistyped_check_fails_rather_than_passes(url: str, path: str, code: int) -> None:
    assert _get(url + path)[0] == code


def test_an_unreachable_api_server_fails_the_check(url: str, store: FakeVerdictStore) -> None:
    store.fail = True
    code, body, _ = _get(f"{url}/verdict/{NAME}")
    assert (code, body) == (503, {"verdict": "unknown", "experiment": NAME})


def test_readiness_needs_no_token_and_says_nothing(url: str) -> None:
    assert _get(f"{url}/readyz", None)[:2] == (200, {"ready": True})
