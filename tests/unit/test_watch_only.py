"""Watch-only experiments: another tool injects the fault, and Tremor judges and never touches."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor import cli, run_resource
from tremor.changewindow import seconds_needed
from tremor.console.describe import effect, plan
from tremor.killswitch import HaltFlag, KillSwitchError
from tremor.kube import IN_CLUSTER
from tremor.lease import lease_name
from tremor.report import render_markdown
from tremor.resources import to_manifest
from tremor.runner import RunStatus, Verdict, run_experiment
from tremor.schema import Experiment, parse_experiment
from tremor.verdict import VerdictFeed

from .fakes import FakeClock, FakeEngine, FakeProber
from .freezes import frozen_today, use_config
from .killswitch_fakes import MemorySwitch
from .runner_fakes import FakeCluster
from .signers import approvals_yaml, signed_approval
from .verdict_fakes import FakeVerdictStore

NS = "tremor-system"
JOB = "tremor-demo-survives-pod-loss-0123456789"
NAME = "demo-survives-pod-loss"
EXTERNAL = {"type": "external", "tool": "Gremlin", "description": "blackhole to the cache"}


def _doc(valid_yaml: str, **changes: Any) -> dict[str, Any]:
    return {**yaml.safe_load(valid_yaml), "fault": dict(EXTERNAL), **changes}


@pytest.fixture
def watch_yaml(valid_yaml: str) -> str:
    return yaml.safe_dump(_doc(valid_yaml))


@pytest.fixture
def watch(watch_yaml: str) -> Experiment:
    # 30s duration, 5s interval. demo-responds aborts after 2 failures in a row.
    return parse_experiment(watch_yaml)


# --- the file -------------------------------------------------------------------------


def test_an_external_fault_names_the_tool_and_what_it_will_do(watch: Experiment) -> None:
    assert watch.fault.type == "external"
    assert watch.fault.summary() == "Gremlin: blackhole to the cache"


@pytest.mark.parametrize("missing", ["tool", "description"])
def test_an_approver_must_be_told_who_injects_and_what(valid_yaml: str, missing: str) -> None:
    fault = {k: v for k, v in EXTERNAL.items() if k != missing}
    with pytest.raises(ValidationError, match=missing):
        parse_experiment(yaml.safe_dump(_doc(valid_yaml, fault=fault)))


def test_watching_needs_something_to_watch(valid_yaml: str) -> None:
    doc = _doc(valid_yaml, steadyState={}, abortConditions=[])
    with pytest.raises(ValidationError, match="at least one probe"):
        parse_experiment(yaml.safe_dump(doc))


def test_a_restore_is_refused_because_tremor_could_not_do_it(valid_yaml: str) -> None:
    doc = _doc(valid_yaml, restore={"timeoutSeconds": 60})
    with pytest.raises(ValidationError, match="restore"):
        parse_experiment(yaml.safe_dump(doc))


@pytest.mark.parametrize(
    ("field", "value"),
    [("percent", 50), ("excludeLabels", ["tier=canary"]), ("podDisruptionBudgets", "ignore")],
)
def test_targeting_that_only_the_other_tool_could_keep_is_refused(
    valid_yaml: str, field: str, value: Any
) -> None:
    doc = _doc(valid_yaml)
    doc["blastRadius"][field] = value
    with pytest.raises(ValidationError, match=rf"{field}.*'external'"):
        parse_experiment(yaml.safe_dump(doc))


def test_a_watch_of_one_workload_names_it_everywhere(
    valid_yaml: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = _doc(valid_yaml)
    del doc["blastRadius"]["labelSelector"]
    doc["blastRadius"]["workloadRef"] = {"kind": "Deployment", "name": "demo"}
    exp = parse_experiment(yaml.safe_dump(doc))

    file = tmp_path / "watch.yaml"
    file.write_text(yaml.safe_dump(doc))
    assert cli.main(["plan", str(file)]) == 0
    assert "aimed at pods of deployment/demo in namespace" in capsys.readouterr().out

    head = plan(exp.model_dump(mode="json", by_alias=True))["head"]
    assert "aimed at pods of deployment/demo in namespace" in head

    row = next(x for x in render_markdown(_watch(exp)).splitlines() if "Blast radius |" in x)
    assert "`deployment/demo`, not enforced |" in row


def test_a_stored_record_of_a_watch_can_be_read_back(watch: Experiment) -> None:
    assert Experiment.model_validate(watch.model_dump(by_alias=True)) == watch


def test_a_change_window_need_only_fit_the_watch(watch: Experiment) -> None:
    assert seconds_needed(watch) == 30


# --- the run --------------------------------------------------------------------------


def _watch(exp: Experiment, prober: FakeProber | None = None, **kw: Any) -> Any:
    clock = kw.pop("clock", None) or FakeClock()
    return run_experiment(
        exp, None, observe=True, prober=prober or FakeProber(), sleep=clock.sleep, clock=clock, **kw
    )


def test_an_engine_is_never_given_an_external_fault(watch: Experiment) -> None:
    engine = FakeEngine()
    with pytest.raises(ValueError, match="external"):
        run_experiment(watch, engine, prober=FakeProber())
    assert engine.calls == []


def test_a_tripped_abort_condition_refutes_and_the_watch_goes_on(valid_yaml: str) -> None:
    """The probe tolerates every failure, so only the abort condition can refute."""
    doc = _doc(valid_yaml)
    doc["steadyState"]["probes"][0]["toleratedFailures"] = 100
    prober = FakeProber(script={"demo-responds": [True, False, False, True]})
    result = _watch(parse_experiment(yaml.safe_dump(doc)), prober)
    assert result.status is RunStatus.COMPLETED
    assert result.verdict is Verdict.REFUTED
    # It kept watching, so the record shows the service come back.
    assert [r.ok for r in result.probe_results if r.name == "demo-responds"][-1] is True


class _LaterSwitch(MemorySwitch):
    def __init__(self, clock: FakeClock, on_at: float, error: bool = False) -> None:
        super().__init__()
        self._clock, self._on_at, self._error = clock, on_at, error

    def read(self) -> HaltFlag | None:
        if self._clock() < self._on_at:
            return None
        if self._error:
            raise KillSwitchError("API server unavailable")
        return HaltFlag(reason="incident", by="alice")


@pytest.mark.parametrize("error", [False, True])
def test_the_kill_switch_ends_a_watch(watch: Experiment, error: bool) -> None:
    clock = FakeClock()
    result = _watch(watch, clock=clock, kill_switch=_LaterSwitch(clock, 7, error))
    assert clock.now <= 12
    assert (result.status, result.verdict) == (RunStatus.ABORTED, Verdict.INCONCLUSIVE)
    assert result.abort_cause == "kill-switch"
    assert (result.injection, result.restore) == (None, None)


def test_a_watch_does_not_start_while_the_kill_switch_is_on(watch: Experiment) -> None:
    clock = FakeClock()
    prober = FakeProber()
    result = _watch(watch, prober, clock=clock, kill_switch=_LaterSwitch(clock, 0))
    assert result.verdict is Verdict.INCONCLUSIVE
    assert [r.phase for r in result.probe_results if r.phase == "during"] == []


def test_the_report_says_who_injected_and_what_tremor_cannot_know(watch: Experiment) -> None:
    text = render_markdown(_watch(watch))
    assert "| Effect | Gremlin: blackhole to the cache |" in text
    assert "cannot tell whether" in text
    assert "No fault was injected." not in text
    assert "not enforced" in text


def test_the_console_says_who_injects(watch: Experiment) -> None:
    record = watch.model_dump(mode="json", by_alias=True)
    assert effect(record) == "Gremlin: blackhole to the cache"
    told = plan(record)
    assert told["head"] == (
        "Watches while Gremlin injects: blackhole to the cache, "
        "aimed at pods matching app=demo in namespace tremor-demo."
    )
    assert told["lines"][0] == "Watches for 30s, checking probes every 5s."
    assert "Refutes if demo-responds fails 2 checks in a row." in told["lines"]
    assert not any("restored" in line or "Aborts" in line for line in told["lines"])


# --- the command line -----------------------------------------------------------------


def test_tremor_run_refuses_and_points_to_observe(
    watch_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    path = tmp_path / "watch.yaml"
    path.write_text(watch_yaml, encoding="utf-8")

    def no_engine(*_: Any) -> Any:
        raise AssertionError("no engine may be built")

    monkeypatch.setattr(cli, "build_engine", no_engine)
    for extra in (["--yes"], ["--dry-run"]):
        assert cli.main(["run", str(path), *extra]) == cli.EXIT_USAGE
        assert "tremor observe" in capsys.readouterr().err


def test_plan_says_tremor_only_watches(watch_yaml: str, tmp_path: Path, capsys: Any) -> None:
    path = tmp_path / "watch.yaml"
    path.write_text(watch_yaml, encoding="utf-8")
    assert cli.main(["plan", str(path)]) == 0
    assert "watch only, while Gremlin injects: blackhole to the cache" in capsys.readouterr().out
    assert cli.main(["plan", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["external"] == {
        "tool": "Gremlin",
        "description": "blackhole to the cache",
        "summary": "Gremlin: blackhole to the cache",
    }


# --- the run Job ----------------------------------------------------------------------


@pytest.fixture
def cluster(
    watch_yaml: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _no_user_tool_config: None
) -> FakeCluster:
    use_config(tmp_path, monkeypatch, approvals_yaml() + "verdictEndpoint: {}\n")
    c = FakeCluster()
    manifest = to_manifest(yaml.safe_load(watch_yaml), namespace=NS)
    c.add_experiment(manifest)
    approval = signed_approval(manifest, "run-1", namespace=NS)
    approval["status"] = {"phase": "Starting", "job": JOB}
    c.add_approval(approval)
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    monkeypatch.setattr(run_resource, "build_cluster_api", lambda: (c, c.leases))
    monkeypatch.setattr(run_resource, "DEFAULT_REPORT_DIR", str(tmp_path / "reports"))

    def never(*_: Any) -> Any:
        raise AssertionError("a watch must not build an engine, a fault ledger or Events")

    for name in ("build_engine", "build_workload_engine", "build_node_engine", "build_event_apis"):
        monkeypatch.setattr(cli, name, never)
    monkeypatch.setattr(cli, "_ledger_preflight", never)
    return c


@pytest.fixture
def verdicts(cluster: FakeCluster, monkeypatch: pytest.MonkeyPatch) -> FakeVerdictStore:
    store = FakeVerdictStore(cluster)
    monkeypatch.setattr(run_resource, "build_verdict_store", lambda namespace: store)
    return store


def _job(tmp_path: Path) -> tuple[int, dict[str, Any]]:
    log = tmp_path / "termination-log"
    args = ["run-resource", NAME, "--approval", "run-1", "--job-name", JOB]
    code = cli.main([*args, "--namespace", NS, "--termination-log", str(log)])
    return code, json.loads(log.read_text(encoding="utf-8"))


def test_a_signed_watch_runs_in_the_cluster_and_injects_nothing(
    cluster: FakeCluster, verdicts: FakeVerdictStore, tmp_path: Path
) -> None:
    code, summary = _job(tmp_path)
    assert (code, summary["verdict"], summary["status"]) == (0, "held", "completed")
    assert (summary["restoreOk"], summary["ledgerState"]) == (None, None)
    report = json.loads(Path(summary["reportJson"]).read_text(encoding="utf-8"))
    assert report["engine"] == "external"
    assert report["blastRadiusEnforced"] is False
    assert report["injection"] is None
    assert report["approvedBy"] == "alice"
    assert report["context"] == IN_CLUSTER
    assert verdicts.live[NAME].verdict == "held"
    assert cluster.leases.objects == {}


def test_a_watch_keeps_tremors_own_faults_out_of_its_namespace(
    cluster: FakeCluster,
    verdicts: FakeVerdictStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held: list[bool] = []
    key = f"{NS}/{lease_name('namespace/tremor-demo')}"

    class Prober(FakeProber):
        def evaluate(self, probe: Any) -> Any:
            held.append(key in cluster.leases.objects)
            return super().evaluate(probe)

    monkeypatch.setattr(cli, "build_prober", lambda *_: Prober())
    _job(tmp_path)
    assert held
    assert all(held)


def test_a_watch_needs_a_signature_like_any_other_run(
    cluster: FakeCluster, verdicts: FakeVerdictStore, tmp_path: Path
) -> None:
    del cluster.approvals["run-1"]["spec"]["signatures"]
    code, summary = _job(tmp_path)
    assert code == 2
    assert "not signed" in summary["refused"]
    assert verdicts.live == {}


def test_a_watchs_approval_cannot_start_a_fault(
    cluster: FakeCluster, verdicts: FakeVerdictStore, tmp_path: Path
) -> None:
    cluster.experiments[NAME]["spec"]["fault"] = {"type": "pod-delete"}
    code, summary = _job(tmp_path)
    assert code == 2
    assert "changed since it was approved" in summary["refused"]


def test_a_freeze_refuses_a_watch_so_the_other_tool_is_told_no(
    cluster: FakeCluster,
    verdicts: FakeVerdictStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_config(tmp_path, monkeypatch, approvals_yaml() + frozen_today())
    code, summary = _job(tmp_path)
    assert code == 2
    assert summary["refusal"]["by"] == "change-window"


# --- the verdict it publishes ---------------------------------------------------------


def _published(exp: Experiment, prober: FakeProber) -> tuple[Any, list[str]]:
    store = FakeVerdictStore()
    feed = VerdictFeed(store, exp, job="job-1", owner_uid="uid-1")
    clock = FakeClock()

    def sleep(seconds: float) -> None:
        time.sleep(0.002)  # lets the feed's thread see each state
        clock.sleep(seconds)

    feed.start("r1")
    time.sleep(0.02)
    result = run_experiment(
        exp,
        None,
        observe=True,
        prober=prober,
        observers=[feed],
        on_result=feed.probe,
        sleep=sleep,
        clock=clock,
    )
    feed.finish(result.verdict.value)
    assert feed.close() is None
    return result, store.history


def test_nobody_is_told_to_go_ahead_before_the_first_check_passes(watch: Experiment) -> None:
    _, history = _published(watch, FakeProber())
    assert history == ["starting", "running", "held"]
    _, history = _published(watch, FakeProber(script={"demo-responds": [False]}))
    assert history == ["starting", "inconclusive"]


def test_a_refutation_that_was_served_is_never_taken_back(valid_yaml: str) -> None:
    doc = _doc(valid_yaml)
    doc["steadyState"]["probes"][0]["toleratedFailures"] = 100
    prober = FakeProber(script={"demo-responds": [True, False, False, True]})
    result, history = _published(parse_experiment(yaml.safe_dump(doc)), prober)
    assert result.verdict is Verdict.REFUTED
    assert history == ["starting", "running", "refuted"]
