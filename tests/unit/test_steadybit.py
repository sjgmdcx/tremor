"""The Steadybit extension: Tremor experiments as targets of one ActionKit action."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

import pytest

from tremor import steadybit
from tremor.resources import api_group
from tremor.steadybit import ACTION_PATH, DISCOVERY_PATH, Extension

from .steadybit_fakes import NS, FakeCluster, experiment

EXECUTION = "0b8a3f5e-6c1d-4f0e-9a57-3f8f0a2f7c11"
RUNNING = {"phase": "Running", "approval": "standing", "job": "j"}
HELD = {
    **RUNNING,
    "phase": "Completed",
    "verdict": "held",
    "runStatus": "completed",
    "runId": "r1",
    "restoreOk": True,
    "passed": True,
    "message": "run completed, verdict held",
}
REFUTED = {**HELD, "verdict": "refuted", "passed": False, "message": "http://shop.internal/ 503"}
STOPPED = {**HELD, "verdict": "inconclusive", "runStatus": "aborted", "passed": False}
REFUSED = {"phase": "Refused", "passed": False, "message": "a change window is closed"}


class Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class Step:
    """What the agent does with one step: it hands back whatever state it was last given."""

    def __init__(self, cluster: FakeCluster, execution: str = EXECUTION) -> None:
        self.cluster = cluster
        self.clock = Clock()
        self.extension = Extension(
            cluster, namespace=NS, cluster_name="prod-eu", clock=self.clock, sleep=self.clock.sleep
        )
        self.execution = execution
        self.state: dict[str, Any] = {}

    def call(self, step: str, **body: Any) -> tuple[int, dict[str, Any]]:
        status, answer = self.extension.answer(
            "POST",
            f"{ACTION_PATH}/{step}",
            {"executionId": self.execution, "state": self.state, **body},
        )
        self.state = answer.get("state", self.state)
        return status, answer

    def prepare(self, name: str = "demo", **extra: Any) -> dict[str, Any]:
        target = {
            "name": name,
            "attributes": {
                "tremor.experiment": [name],
                "tremor.namespace": [NS],
                "k8s.cluster-name": ["prod-eu"],
            },
        }
        body: dict[str, Any] = {"config": {"duration": 600_000}, "target": target, **extra}
        status, answer = self.call("prepare", **body)
        assert status == 200
        return answer

    def started(self) -> Step:
        assert "error" not in self.prepare()
        status, answer = self.call("start")
        assert status == 200
        assert "error" not in answer
        return self

    def status(self) -> dict[str, Any]:
        self.clock.now += 5
        code, answer = self.call("status")
        assert code == 200
        return answer

    @property
    def request(self) -> dict[str, Any]:
        (request,) = self.cluster.requests.values()
        return request


@pytest.fixture
def step() -> Step:
    return Step(FakeCluster(experiment()))


# --- what Steadybit is told -------------------------------------------------------------


def _get(extension: Extension, path: str) -> dict[str, Any]:
    status, answer = extension.answer("GET", path, None)
    assert status == 200, answer
    return answer


def test_every_path_it_names_answers(step: Step) -> None:
    index = _get(step.extension, "/")
    assert index.pop("targetEnrichmentRules") == []  # required, even if empty
    assert set(index) == {"actions", "discoveries", "targetTypes", "targetAttributes"}
    for refs in index.values():
        for ref in refs:
            assert ref["method"] == "GET"
            _get(step.extension, ref["path"])
    action = _get(step.extension, index["actions"][0]["path"])
    for name in ("prepare", "start", "status", "stop"):
        assert action[name] == {**action[name], "method": "POST"}
        assert action[name]["path"] == f"{ACTION_PATH}/{name}"


def test_the_action_takes_one_experiment_and_a_time_limit(step: Step) -> None:
    action = _get(step.extension, ACTION_PATH)
    assert action["timeControl"] == "internal"
    assert action["targetSelection"]["quantityRestriction"] == "exactly_one"
    # Steadybit cancels an experiment that goes on 15 minutes longer than its steps say.
    (duration,) = action["parameters"]
    assert (duration["name"], duration["type"]) == ("duration", "duration")


def test_ids_follow_the_forks_api_group(step: Step, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(steadybit, "api_group", lambda: "tremor.acme.example")
    action = _get(step.extension, ACTION_PATH)
    assert action["id"] == "tremor.acme.example.run"
    kind = _get(step.extension, _get(step.extension, "/")["targetTypes"][0]["path"])
    assert kind["id"] == action["targetSelection"]["targetType"] == "tremor.acme.example.experiment"


def test_a_changed_definition_needs_a_new_version(
    step: Step, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Steadybit ignores a change that keeps the version, so raise it and then this digest."""
    monkeypatch.setattr(steadybit, "api_group", lambda: "tremor.acme.example")
    told = [
        _get(step.extension, ACTION_PATH),
        _get(step.extension, _get(step.extension, "/")["targetTypes"][0]["path"]),
    ]
    digest = hashlib.sha256(json.dumps(told, sort_keys=True).encode()).hexdigest()[:16]
    assert (steadybit.DEFINITION_VERSION, digest) == ("1.0.0", "60ca71c5ebc5cfb6")


def test_it_offers_only_experiments_that_may_be_asked_for() -> None:
    phases = ["Ready", "Running", "AwaitingApproval", "Completed", "Scheduled", "Invalid", None]
    cluster = FakeCluster(*(experiment(f"e{i}", phase) for i, phase in enumerate(phases)))
    targets = _get(Step(cluster).extension, f"{DISCOVERY_PATH}/targets")["targets"]
    assert [t["label"] for t in targets] == ["e0", "e1"]


def test_a_target_says_where_it_acts_and_nothing_it_looks_at(step: Step) -> None:
    (target,) = _get(step.extension, f"{DISCOVERY_PATH}/targets")["targets"]
    assert target["id"] == f"prod-eu/{NS}/demo"
    assert target["targetType"] == f"{api_group()}.experiment"
    assert target["attributes"] == {
        "tremor.experiment": ["demo"],
        "tremor.namespace": [NS],
        "tremor.fault": ["pod-delete"],
        "k8s.cluster-name": ["prod-eu"],
        "k8s.namespace": ["shop"],
    }


def test_an_unreadable_cluster_is_not_an_empty_one(step: Step) -> None:
    """A 200 with no targets would make Steadybit forget them all."""
    step.cluster.fail = 500
    status, answer = step.extension.answer("GET", f"{DISCOVERY_PATH}/targets", None)
    assert status == 503
    assert answer["type"].endswith("#discovery-not-ready")


# --- a step -----------------------------------------------------------------------------


def test_a_run_that_holds_completes_the_step(step: Step) -> None:
    step.prepare(executionContext={"experimentKey": "ADM-7", "executionId": 42})
    assert step.cluster.requests == {}  # preparing changes nothing
    step.call("start")
    spec = step.request["spec"]
    assert spec["experiment"] == "demo"
    assert spec["requestedBy"] == "steadybit ADM-7/42"

    assert step.status()["completed"] is False
    step.cluster.answer = RUNNING
    assert step.status()["completed"] is False
    step.cluster.answer = HELD
    answer = step.status()
    assert answer["completed"] is True
    assert "error" not in answer
    assert "r1" in answer["summary"]["text"]
    assert len(set(step.cluster.beats)) == 3

    assert step.call("stop")[0] == 200
    assert "cancel" not in step.request["spec"]


@pytest.mark.parametrize(
    ("end", "status"),
    [
        (REFUTED, "failed"),
        (STOPPED, "errored"),
        (REFUSED, "errored"),
        ({"phase": "Failed", "passed": False, "message": "the Job ended"}, "errored"),
        # Not a pass without the runner's word for it.
        ({"phase": "Completed", "verdict": "held"}, "errored"),
    ],
)
def test_nothing_else_is_a_pass(step: Step, end: dict[str, Any], status: str) -> None:
    step.started().cluster.answer = end
    answer = step.status()
    assert answer["completed"] is True
    assert answer["error"]["status"] == status


def test_a_refusal_says_why(step: Step) -> None:
    step.started().cluster.answer = REFUSED
    assert "a change window is closed" in step.status()["error"]["detail"]


def test_what_a_run_saw_stays_in_its_report(step: Step) -> None:
    """Steadybit's platform is usually outside the company's network."""
    step.started().cluster.answer = REFUTED
    answer = json.dumps(step.status())
    assert "shop.internal" not in answer
    assert "r1" in answer


def test_a_target_left_broken_is_said_at_the_end_and_at_stop(step: Step) -> None:
    step.started().cluster.answer = {**REFUTED, "restoreOk": False}
    assert "not restored" in step.status()["error"]["detail"]
    status, answer = step.call("stop")
    assert status == 200  # an error status would only make the agent ask again
    assert "not restored" in answer["error"]["title"]


# --- stopping ---------------------------------------------------------------------------


def test_stop_cancels_the_run_and_waits_for_the_restore(step: Step) -> None:
    step.started().cluster.answer = RUNNING
    step.status()
    step.cluster.after_cancel = STOPPED
    step.cluster.reads_to_stop = 3
    status, answer = step.call("stop")
    assert status == 200
    assert "error" not in answer
    assert step.request["spec"]["cancel"] is True


def test_a_slow_restore_makes_the_agent_ask_again(step: Step) -> None:
    """The agent repeats a stop that got an error status, and gives up on one that got 200."""
    step.started().cluster.answer = RUNNING
    before = step.clock.now
    status, answer = step.call("stop")
    assert status == 500
    assert "still" in answer["title"]
    assert step.clock.now - before <= 10
    step.cluster.answer = STOPPED
    assert step.call("stop")[0] == 200


def test_stop_before_the_runner_answered_is_enough(step: Step) -> None:
    """A cancelled request never starts a run, so there is nothing to wait for."""
    step.started()
    assert step.call("stop")[0] == 200
    assert step.request["spec"]["cancel"] is True


def test_stop_without_a_request_is_done(step: Step) -> None:
    step.prepare()
    assert step.call("stop") == (200, {})


def test_stop_that_cannot_reach_the_cluster_is_asked_again(step: Step) -> None:
    step.started().cluster.fail = 500
    assert step.call("stop")[0] == 500


def test_a_step_can_only_stop_its_own_run(step: Step) -> None:
    step.started().cluster.answer = RUNNING
    other = Step(step.cluster, execution=str(uuid.uuid4()))
    other.state = dict(step.state)
    assert other.call("stop") == (200, {})
    assert "cancel" not in step.request["spec"]


# --- when things go wrong -----------------------------------------------------------------


def test_a_repeated_start_does_not_ask_twice(step: Step) -> None:
    step.started()
    status, answer = step.call("start")
    assert status == 200
    assert "error" not in answer
    assert len(step.cluster.requests) == 1


def test_a_refused_start_is_an_error(step: Step) -> None:
    step.prepare()
    step.cluster.fail = 403
    status, answer = step.call("start")
    assert status == 200
    assert answer["error"]["status"] == "errored"


def test_a_short_outage_does_not_end_the_step_and_a_long_one_does(step: Step) -> None:
    step.started().cluster.answer = RUNNING
    step.status()
    step.cluster.fail = 503
    answer = step.status()
    assert answer["completed"] is False
    assert "error" not in answer
    step.clock.now += 60
    answer = step.status()
    assert answer["completed"] is True
    assert "not known" in answer["error"]["detail"]


def test_a_deleted_request_ends_the_step(step: Step) -> None:
    step.started().cluster.requests.clear()
    assert "deleted" in step.status()["error"]["detail"]


def test_no_runner_is_an_error_and_the_request_is_cancelled(step: Step) -> None:
    step.started()
    for _ in range(35):
        assert step.status()["completed"] is False
    step.clock.now += 10
    answer = step.status()
    assert "no runner" in answer["error"]["title"]
    assert step.request["spec"]["cancel"] is True


def test_a_run_longer_than_allowed_is_cancelled(step: Step) -> None:
    step.started().cluster.answer = RUNNING
    step.clock.now += 600
    answer = step.status()
    assert answer["error"]["status"] == "errored"
    assert step.request["spec"]["cancel"] is True


# --- prepare ----------------------------------------------------------------------------


def test_too_short_a_limit_is_refused_before_anything_starts(step: Step) -> None:
    """30s of fault and 90s of restore, and time to start the Job."""
    error = step.prepare(config={"duration": 120_000})["error"]
    assert "180s" in error["detail"]
    assert "error" not in step.prepare(config={"duration": 180_000})


@pytest.mark.parametrize("phase", ["AwaitingApproval", "Completed", "Stale", "Scheduled", None])
def test_an_experiment_nobody_approved_is_refused_early(phase: str | None) -> None:
    step = Step(FakeCluster(experiment(phase=phase)))
    assert "approved" in step.prepare()["error"]["detail"]


def test_an_experiment_that_is_gone_is_refused(step: Step) -> None:
    assert "error" in step.prepare("other")


def test_a_target_from_another_cluster_is_refused(step: Step) -> None:
    for key, value in (("k8s.cluster-name", "prod-us"), ("tremor.namespace", "elsewhere")):
        attributes = {
            "tremor.experiment": ["demo"],
            "tremor.namespace": [NS],
            "k8s.cluster-name": ["prod-eu"],
            key: [value],
        }
        answer = step.prepare(target={"name": "demo", "attributes": attributes})
        assert value in answer["error"]["detail"]


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        {},
        {"executionId": "../x", "state": {}},
        {"executionId": EXECUTION, "state": {"experiment": "../x"}},
        {"executionId": EXECUTION, "state": []},
        {"executionId": EXECUTION, "state": {"experiment": "demo", "startedAt": "soon"}},
    ],
)
def test_a_malformed_call_is_refused(step: Step, body: Any) -> None:
    for name in ("start", "status", "stop"):
        status, answer = step.extension.answer("POST", f"{ACTION_PATH}/{name}", body)
        assert status == 400
        assert answer["title"]
    assert step.cluster.requests == {}


def test_prepare_with_nonsense_is_refused(step: Step) -> None:
    good = {"tremor.experiment": ["demo"], "tremor.namespace": [NS]}
    for target, config in (
        (None, {"duration": 600_000}),
        ({"name": "demo", "attributes": {}}, {"duration": 600_000}),
        ({"name": "demo", "attributes": good}, {}),
        ({"name": "demo", "attributes": good}, {"duration": "long"}),
        ({"name": "demo", "attributes": good}, {"duration": True}),
    ):
        body = {"executionId": EXECUTION, "target": target, "config": config}
        status, answer = step.extension.answer("POST", f"{ACTION_PATH}/prepare", body)
        assert status == 400 or "error" in answer


def test_other_paths_and_methods_are_not_found(step: Step) -> None:
    for method, path in (("GET", "/x"), ("POST", "/"), ("GET", f"{ACTION_PATH}/start")):
        assert step.extension.answer(method, path, {})[0] in {404, 405}


def test_an_odd_experiment_key_does_not_stop_the_step(step: Step) -> None:
    step.prepare(executionContext={"experimentKey": "é<x>" * 60, "executionId": 1})
    step.call("start")
    assert step.request["spec"]["requestedBy"].startswith("steadybit")
