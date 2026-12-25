"""tremor request --platform: the parts of a step that only one chaos platform needs."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from tremor import cli, kube, platform_step

from .fakes import FakeClock
from .test_cli_request import HELD, NS, REFUSED, REFUTED, RUNNING, STOPPED, ApiError, _use

HERE = "chaos"
NODE = "release-check-x7k2p"


class FakeCluster:
    """What the step reads and writes besides its run request."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}
        self.pods: list[dict[str, Any]] = []
        self.written: list[dict[str, Any]] = []
        self.fail: int | None = None

    def _maybe_fail(self) -> None:
        if self.fail:
            raise ApiError(self.fail)

    def get(self, group: str, plural: str, namespace: str, name: str) -> dict[str, Any]:
        self._maybe_fail()
        assert namespace == HERE
        if (plural, name) not in self.objects:
            raise ApiError(404)
        return copy.deepcopy(self.objects[plural, name])

    def create(self, group: str, plural: str, namespace: str, body: dict[str, Any]) -> None:
        self._maybe_fail()
        assert (plural, body["metadata"]["name"]) not in self.objects
        self._store(plural, body)

    def replace(self, group: str, plural: str, namespace: str, body: dict[str, Any]) -> None:
        self._maybe_fail()
        assert (plural, body["metadata"]["name"]) in self.objects
        self._store(plural, body)

    def _store(self, plural: str, body: dict[str, Any]) -> None:
        self.objects[plural, body["metadata"]["name"]] = copy.deepcopy(body)
        self.written.append(copy.deepcopy(body))

    def pod(self, namespace: str, name: str) -> dict[str, Any]:
        self._maybe_fail()
        return next(p for p in self.pods if p["metadata"]["name"] == name)

    def pods_of_job(self, namespace: str, job: str) -> list[dict[str, Any]]:
        self._maybe_fail()
        return [p for p in self.pods if p["metadata"]["labels"]["job-name"] == job]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    return clock


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> FakeCluster:
    cluster = FakeCluster()
    monkeypatch.setattr(platform_step, "build_cluster", lambda context: cluster)
    monkeypatch.setattr(kube, "pod_namespace", lambda: HERE)
    return cluster


def _step(platform: str, *extra: str) -> int:
    return cli.main(["request", "demo", "--namespace", NS, "--platform", platform, *extra])


# --- Chaos Mesh ---------------------------------------------------------------------------


def _node(**conditions: str) -> dict[str, Any]:
    listed = [{"type": t, "status": s, "reason": ""} for t, s in conditions.items()]
    return {"metadata": {"name": NODE}, "status": {"conditions": listed}}


@pytest.fixture
def workflow(monkeypatch: pytest.MonkeyPatch, cluster: FakeCluster) -> FakeCluster:
    monkeypatch.setenv("WORKFLOW_NODE", NODE)
    cluster.objects["workflownodes", NODE] = _node(DeadlineExceed="False")
    return cluster


@pytest.mark.parametrize(("end", "code"), [(HELD, 0), (REFUTED, 1), (REFUSED, 2)])
def test_a_workflow_task_reports_by_its_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    workflow: FakeCluster,
    end: dict[str, Any],
    code: int,
) -> None:
    runner = _use(monkeypatch, clock, (5, RUNNING), (40, end))
    assert _step("chaos-mesh") == code
    assert runner.request is not None
    assert runner.request["spec"]["requestedBy"] == f"Chaos Mesh {HERE}/{NODE}"
    assert workflow.written == []


@pytest.mark.parametrize("condition", ["Aborted", "DeadlineExceed"])
def test_a_workflow_that_stops_its_task_stops_the_run(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    workflow: FakeCluster,
    capsys: pytest.CaptureFixture[str],
    condition: str,
) -> None:
    """Chaos Mesh leaves the pod running in both cases, so the step has to look."""
    runner = _use(monkeypatch, clock, (5, RUNNING), (300, HELD))
    runner.after_cancel = STOPPED

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if clock.now >= 20:
            workflow.objects["workflownodes", NODE] = _node(**{condition: "True"})

    monkeypatch.setattr(cli, "_sleep", sleep)
    assert _step("chaos-mesh") == 1
    assert runner.cancelled_at is not None
    assert runner.cancelled_at <= 30
    assert condition in capsys.readouterr().err


def test_a_deleted_workflow_stops_the_run(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, workflow: FakeCluster
) -> None:
    runner = _use(monkeypatch, clock, (5, RUNNING), (300, HELD))
    runner.after_cancel = STOPPED

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if clock.now >= 20:
            workflow.objects.clear()

    monkeypatch.setattr(cli, "_sleep", sleep)
    assert _step("chaos-mesh") == 1
    assert runner.cancelled_at is not None


@pytest.mark.parametrize(("outage", "code"), [(30, 0), (120, 1)])
def test_a_workflow_that_cannot_be_read_stops_the_run_after_a_while(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    workflow: FakeCluster,
    outage: int,
    code: int,
) -> None:
    runner = _use(monkeypatch, clock, (5, RUNNING), (200, HELD))
    runner.after_cancel = STOPPED

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        workflow.fail = 503 if 20 <= clock.now < 20 + outage else None

    monkeypatch.setattr(cli, "_sleep", sleep)
    assert _step("chaos-mesh") == code


def test_nothing_is_asked_if_the_step_could_not_be_stopped(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    workflow: FakeCluster,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = _use(monkeypatch, clock, (5, HELD))
    workflow.fail = 403
    assert _step("chaos-mesh") == 2
    assert runner.request is None
    assert "workflownodes" in capsys.readouterr().err


def test_a_task_that_starts_too_late_asks_for_nothing(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, workflow: FakeCluster
) -> None:
    runner = _use(monkeypatch, clock, (5, HELD))
    workflow.objects["workflownodes", NODE] = _node(Aborted="True")
    assert _step("chaos-mesh") == 2
    assert runner.request is None


def test_the_workflow_node_has_to_be_named(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    cluster: FakeCluster,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("WORKFLOW_NODE", raising=False)
    runner = _use(monkeypatch, clock, (5, HELD))
    assert _step("chaos-mesh") == 2
    assert runner.request is None
    assert "WORKFLOW_NODE" in capsys.readouterr().err


# --- LitmusChaos --------------------------------------------------------------------------

RESULT = "release-tremor-step"


def _pod(name: str) -> dict[str, Any]:
    return {
        "metadata": {
            "name": name,
            "labels": {"job-name": "tremor-step-ab12cd"},
            "ownerReferences": [{"kind": "Job", "uid": "job-uid"}],
        }
    }


@pytest.fixture
def litmus(monkeypatch: pytest.MonkeyPatch, cluster: FakeCluster) -> FakeCluster:
    for name, value in {
        "CHAOSENGINE": "release",
        "EXPERIMENT_NAME": "tremor-step",
        "CHAOS_NAMESPACE": HERE,
        "CHAOS_UID": "engine-uid",
        "POD_NAME": "tremor-step-ab12cd-x1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("INSTANCE_ID", raising=False)
    cluster.pods = [_pod("tremor-step-ab12cd-x1")]
    return cluster


UNKNOWN = {**REFUTED, "phase": "Failed", "verdict": "inconclusive", "message": "no result"}


@pytest.mark.parametrize(
    ("end", "phase", "verdict", "score", "passed", "failed"),
    [
        (HELD, "Completed", "Pass", "100", 1, 0),
        (REFUTED, "Completed", "Fail", "0", 0, 1),
        (UNKNOWN, "Error", "Error", "0", 0, 0),
        (REFUSED, "Error", "Error", "0", 0, 0),
    ],
)
def test_litmus_gets_a_chaos_result(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    litmus: FakeCluster,
    end: dict[str, Any],
    phase: str,
    verdict: str,
    score: str,
    passed: int,
    failed: int,
) -> None:
    runner = _use(monkeypatch, clock, (5, RUNNING), (40, end))
    # Its Job starts a failed pod again, so the exit code says only that a result was written.
    assert _step("litmus") == 0
    first, last = litmus.written
    assert first["status"]["experimentStatus"]["phase"] == "Running"
    assert first["status"]["experimentStatus"]["verdict"] == "Awaited"
    assert last["metadata"]["name"] == RESULT
    assert last["metadata"]["labels"]["chaosUID"] == "engine-uid"
    assert last["spec"] == {"engine": "release", "experiment": "tremor-step"}
    status = last["status"]["experimentStatus"]
    assert (status["phase"], status["verdict"]) == (phase, verdict)
    assert status["probeSuccessPercentage"] == score
    history = last["status"]["history"]
    assert (history["passedRuns"], history["failedRuns"]) == (passed, failed)
    if verdict == "Pass":
        assert "errorOutput" not in status
    else:
        assert end["message"] in status["errorOutput"]["reason"]
    assert runner.request is not None
    assert runner.request["spec"]["requestedBy"] == f"LitmusChaos {HERE}/release"


def test_an_old_pass_is_replaced_before_anything_is_asked(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, litmus: FakeCluster
) -> None:
    litmus.objects["chaosresults", RESULT] = {
        "metadata": {"name": RESULT, "resourceVersion": "7", "labels": {"team": "shop"}},
        "status": {
            "experimentStatus": {"phase": "Completed", "verdict": "Pass"},
            "history": {"passedRuns": 3, "failedRuns": 1, "stoppedRuns": 0},
        },
    }
    _use(monkeypatch, clock, (5, REFUTED))
    assert _step("litmus") == 0
    first, last = litmus.written
    assert first["status"]["experimentStatus"]["verdict"] == "Awaited"
    assert last["metadata"]["resourceVersion"] == "7"
    assert last["metadata"]["labels"] == {"team": "shop", "chaosUID": "engine-uid"}
    assert last["status"]["history"] == {"passedRuns": 3, "failedRuns": 2, "stoppedRuns": 0}


def test_nothing_is_asked_without_a_place_for_the_result(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    litmus: FakeCluster,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner = _use(monkeypatch, clock, (5, HELD))
    litmus.fail = 403
    assert _step("litmus") == 2
    assert runner.request is None
    assert "403" in capsys.readouterr().err


def test_a_result_that_cannot_be_written_at_the_end_is_not_a_success(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, litmus: FakeCluster
) -> None:
    _use(monkeypatch, clock, (5, RUNNING), (40, HELD))

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        litmus.fail = 503 if clock.now >= 20 else None

    monkeypatch.setattr(cli, "_sleep", sleep)
    assert _step("litmus") == 1


def test_a_litmus_abort_is_recorded_as_stopped(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, litmus: FakeCluster
) -> None:
    runner = _use(monkeypatch, clock, (5, RUNNING))
    runner.after_cancel = STOPPED

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if clock.now >= 20 and runner.cancelled_at is None:
            raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_sleep", sleep)
    _step("litmus")
    status = litmus.written[-1]["status"]
    assert status["experimentStatus"]["verdict"] == "Stopped"
    assert status["experimentStatus"]["phase"] == "Stopped"
    assert status["history"]["stoppedRuns"] == 1


def test_a_pod_that_the_job_started_again_asks_for_nothing(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, litmus: FakeCluster
) -> None:
    """Litmus has given up on the Job by then, so a second run would have no reader."""
    runner = _use(monkeypatch, clock, (5, HELD))
    litmus.pods.append(_pod("tremor-step-ab12cd-x0"))
    assert _step("litmus") == 0
    assert runner.request is None
    assert litmus.written[-1]["status"]["experimentStatus"]["verdict"] == "Error"


def test_two_pods_of_one_job_would_use_the_same_request(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, litmus: FakeCluster
) -> None:
    names = []
    for pod in ("tremor-step-ab12cd-x1", "tremor-step-ab12cd-x2"):
        litmus.pods = [_pod(pod)]
        monkeypatch.setenv("POD_NAME", pod)
        runner = _use(monkeypatch, clock, (0, HELD))
        assert _step("litmus") == 0
        assert runner.request is not None
        names.append(runner.request["metadata"]["name"])
    assert names[0] == names[1]


def test_litmus_mode_outside_litmus_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    clock: FakeClock,
    cluster: FakeCluster,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("CHAOSENGINE", raising=False)
    runner = _use(monkeypatch, clock, (5, HELD))
    assert _step("litmus") == 2
    assert runner.request is None
    assert "CHAOSENGINE" in capsys.readouterr().err


def test_a_signal_while_the_result_is_written_does_not_lose_it(
    monkeypatch: pytest.MonkeyPatch, clock: FakeClock, litmus: FakeCluster
) -> None:
    _use(monkeypatch, clock, (0, HELD))
    replace = litmus.replace
    calls: list[Any] = []

    def interrupted(*args: Any) -> None:
        calls.append(args)
        if len(calls) == 1:
            raise KeyboardInterrupt
        replace(*args)

    monkeypatch.setattr(litmus, "replace", interrupted)
    assert _step("litmus") == 0
    assert litmus.written[-1]["status"]["experimentStatus"]["verdict"] == "Pass"
