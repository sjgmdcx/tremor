"""Recording each Krkn-AI scenario as an observe run of its own.

The result files here have the layout that Krkn-AI commit a4f1017 wrote when it was run
with a stand-in for krknctl. tests/fixtures/krkn_ai holds one of those files unchanged.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.findings import load_records
from tremor.krkn_ai import KrknAiError, load_run, record_scenarios
from tremor.report import render_markdown, write_report
from tremor.runner import ProbeResult, RunResult, RunStatus, Verdict
from tremor.schema import parse_experiment
from tremor.symptoms import Symptom

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "krkn_ai"
RUN = "de90c9b2-3e4b-48bb-8657-4cad7501d568"
START = datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc)
#: What Krkn-AI's own clock reads: local time, with nothing to say so.
PARIS = timedelta(hours=1)


def _scenario(
    results: Path,
    ident: int | str,
    start: float,
    end: float,
    *,
    generation: int = 0,
    fmt: str = "yaml",
    **extra: Any,
) -> None:
    def local(seconds: float) -> str:
        return (START + PARIS + timedelta(seconds=seconds)).replace(tzinfo=None).isoformat()

    doc = {
        "generation_id": generation,
        "scenario_id": ident,
        "scenario": {
            "name": "container-scenarios",
            "parameters": [{"name": "namespace", "value": "shop"}],
        },
        "returncode": 0,
        "start_time": local(start),
        "end_time": local(end),
        "fitness_result": {"fitness_score": 50.0},
        **extra,
    }
    out = results / fmt / f"generation_{generation}"
    out.mkdir(parents=True, exist_ok=True)
    text = json.dumps(doc) if fmt == "json" else yaml.safe_dump(doc)
    (out / f"scenario_{ident}.{fmt}").write_text(text, encoding="utf-8")


@pytest.fixture
def results(tmp_path: Path) -> Path:
    out = tmp_path / "krkn" / RUN
    out.mkdir(parents=True)
    summary = {
        "run_id": RUN,
        "status": "completed",
        "start_time": START.isoformat(),
        "end_time": (START + timedelta(seconds=600)).isoformat(),
    }
    (out / "results.json").write_text(json.dumps(summary), encoding="utf-8")
    return out


def _watch(
    valid_yaml: str, *, failing: tuple[float, float] | None = None, seconds: int = 600
) -> RunResult:
    """A watch from a minute before Krkn-AI started, with a check every 5 seconds."""
    doc = yaml.safe_load(valid_yaml)
    doc["fault"] = {"type": "external", "tool": "Krkn-AI", "description": "a search"}
    doc["duration"] = 1200
    exp = parse_experiment(yaml.safe_dump(doc))
    began = START - timedelta(seconds=60)
    checks = []
    for t in range(-60, seconds + 1, 5):
        ok = failing is None or not failing[0] <= t < failing[1]
        for probe in exp.steady_state.probes:
            checks.append(
                ProbeResult(
                    name=probe.name,
                    type=probe.type,
                    phase="before" if t == -60 else "during",
                    ok=ok,
                    detail="ok" if ok else "HTTP 503",
                    symptom=None if ok else Symptom.PROBE_HTTP_STATUS,
                    at=START + timedelta(seconds=t),
                    elapsed_seconds=t + 60,
                )
            )
    return RunResult(
        tremor_version="0",
        run_id="watch0000001",
        experiment=exp,
        engine="external",
        status=RunStatus.COMPLETED,
        verdict=Verdict.HELD if failing is None else Verdict.REFUTED,
        dry_run=False,
        file_hash="abc",
        approved_by="Ada",
        started_at=began,
        finished_at=START + timedelta(seconds=seconds),
        probe_results=checks,
        blast_radius_enforced=False,
    )


# --- Krkn-AI's files ------------------------------------------------------------------


def test_a_real_result_file_is_understood() -> None:
    run = load_run(FIXTURE)
    assert run.run_id == RUN
    (only,) = run.scenarios
    assert (only.generation, only.id, only.name) == (1, "2", "container-scenarios")
    # The file says 19:25:44 in Paris. results.json, which has a zone, gives the offset.
    assert only.started_at == datetime(2026, 12, 23, 18, 25, 44, 966923, tzinfo=timezone.utc)
    assert only.parameters["label-selector"] == "app=web"


@pytest.mark.parametrize("fmt", ["yaml", "json"])
def test_scenarios_come_in_the_order_they_ran(results: Path, fmt: str) -> None:
    _scenario(results, 10, 200, 230, generation=1, fmt=fmt)
    _scenario(results, 9, 100, 130, fmt=fmt)
    _scenario(results, "baseline", 1, 60, fmt=fmt)
    assert [s.id for s in load_run(results).scenarios] == ["baseline", "9", "10"]


def test_a_result_krkn_ai_reused_is_not_a_second_run(results: Path) -> None:
    """It copies the earlier result, times and all, and executes nothing."""
    _scenario(results, 1, 1, 30)
    _scenario(results, 2, 1, 30, generation=1)
    run = load_run(results)
    assert [s.id for s in run.scenarios] == ["1"]
    assert run.reused == {"2": "1"}


def test_an_unfinished_run_needs_to_be_told_the_time_zone(results: Path) -> None:
    (results / "results.json").write_text('{"status": "started"}', encoding="utf-8")
    _scenario(results, 1, 1, 30)
    with pytest.raises(KrknAiError, match="--utc-offset"):
        load_run(results)
    (only,) = load_run(results, utc_offset=PARIS).scenarios
    assert only.started_at == START + timedelta(seconds=1)


def test_times_that_do_not_fit_the_run_are_refused(results: Path) -> None:
    _scenario(results, 1, 1, 30)
    _scenario(results, 2, 3000, 3030)
    for given in (None, PARIS):
        with pytest.raises(KrknAiError, match="do not fit"):
            load_run(results, utc_offset=given)


def test_a_first_scenario_long_after_the_start_is_not_guessed_at(results: Path) -> None:
    _scenario(results, 1, 420, 450)
    with pytest.raises(KrknAiError, match="--utc-offset"):
        load_run(results)


@pytest.mark.parametrize(
    "broken", ["[]", "{", "scenario: !!python/object/apply:os.system [true]", "generation_id: 0"]
)
def test_a_file_that_is_not_a_result_is_refused_by_name(results: Path, broken: str) -> None:
    _scenario(results, 1, 1, 30)
    bad = results / "yaml" / "generation_0" / "scenario_7.yaml"
    bad.write_text(broken, encoding="utf-8")
    with pytest.raises(KrknAiError, match=r"scenario_7\.yaml"):
        load_run(results)


def test_a_directory_without_results_is_refused(tmp_path: Path) -> None:
    with pytest.raises(KrknAiError, match="no scenario results"):
        load_run(tmp_path)


# --- judging --------------------------------------------------------------------------


def _record(results: Path, *watches: RunResult) -> list[RunResult]:
    return record_scenarios(load_run(results), list(watches))


def test_only_the_scenario_that_broke_the_app_is_refuted(results: Path, valid_yaml: str) -> None:
    _scenario(results, "baseline", 1, 60)
    _scenario(results, 0, 62, 120)
    _scenario(results, 1, 122, 180)
    watch = _watch(valid_yaml, failing=(80, 100))

    records = _record(results, watch)

    assert [r.verdict.value for r in records] == ["held", "refuted", "held"]
    broken = records[1]
    assert broken.engine == "external"
    assert broken.blast_radius_enforced is False
    assert broken.experiment == watch.experiment
    assert broken.started_at == START + timedelta(seconds=62)
    assert broken.finished_at == START + timedelta(seconds=120)
    assert broken.symptoms == [Symptom.PROBE_HTTP_STATUS]
    assert broken.scenario is not None
    assert broken.scenario.tool == "Krkn-AI"
    assert broken.scenario.run == RUN
    assert broken.scenario.id == "0"
    assert broken.scenario.watch_run_id == "watch0000001"
    assert broken.scenario.parameters == {"namespace": "shop"}
    assert broken.started_by == "Krkn-AI scenario 0 (container-scenarios)"


def test_a_record_has_the_checks_of_its_own_scenario_only(results: Path, valid_yaml: str) -> None:
    _scenario(results, 0, 62, 120)
    # Its first scenario comes 62 seconds in, which still tells the offset.
    (record,) = _record(results, _watch(valid_yaml))
    probe = record.experiment.steady_state.probes[0].name
    mine = [r for r in record.probe_results if r.name == probe]
    assert [r.phase for r in mine] == ["before", *["during"] * 11, "after"]
    assert mine[0].at == START + timedelta(seconds=60)
    assert mine[0].elapsed_seconds == 0
    assert mine[1].elapsed_seconds == 3
    assert mine[-1].at == START + timedelta(seconds=120)


def test_an_app_still_down_from_the_last_scenario_proves_nothing_about_the_next(
    results: Path, valid_yaml: str
) -> None:
    _scenario(results, 0, 1, 60)
    _scenario(results, 1, 62, 120)
    records = _record(results, _watch(valid_yaml, failing=(40, 90)))
    assert [r.verdict.value for r in records] == ["refuted", "inconclusive"]
    assert records[1].status is RunStatus.NOT_STEADY
    assert Symptom.NOT_STEADY in records[1].symptoms


def test_an_app_that_does_not_come_back_is_refuted(results: Path, valid_yaml: str) -> None:
    """One failed check may be tolerated, but not when it is the last one."""
    text = valid_yaml.replace(
        "    - name: demo-responds\n      type: http\n",
        "    - name: demo-responds\n      type: http\n      toleratedFailures: 5\n",
    )
    _scenario(results, 0, 1, 60)
    (record,) = _record(results, _watch(text, failing=(60, 61)))
    assert record.verdict is Verdict.REFUTED


@pytest.mark.parametrize("seen", [(2, 600), (-60, 50)])
def test_a_scenario_the_watch_did_not_see_whole_is_inconclusive(
    results: Path, valid_yaml: str, seen: tuple[int, int]
) -> None:
    _scenario(results, 0, 1, 60)
    watch = _watch(valid_yaml, seconds=seen[1]).model_copy(
        update={"started_at": START + timedelta(seconds=seen[0])}
    )
    (record,) = _record(results, watch)
    assert record.verdict is Verdict.INCONCLUSIVE
    assert record.status is RunStatus.FAILED
    assert "no watch covered" in (record.error or "")


def test_too_few_checks_prove_nothing(results: Path, valid_yaml: str) -> None:
    _scenario(results, 0, 1, 8)  # one check of each probe
    (record,) = _record(results, _watch(valid_yaml))
    assert record.verdict is Verdict.INCONCLUSIVE
    assert "fewer than two" in (record.error or "")


@pytest.mark.parametrize(
    "extra",
    [
        {"returncode": 1, "fitness_result": {"fitness_score": -1.0}},
        {"outcome": "cancelled"},
    ],
)
def test_a_scenario_that_krkn_did_not_carry_out_proves_nothing(
    results: Path, valid_yaml: str, extra: dict[str, Any]
) -> None:
    _scenario(results, 0, 1, 60, **extra)
    (record,) = _record(results, _watch(valid_yaml))
    assert record.verdict is Verdict.INCONCLUSIVE
    assert record.status is RunStatus.FAILED


@pytest.mark.parametrize("code", [1, 2])
def test_a_scenario_krkn_scored_counts_whatever_its_exit_code(
    results: Path, valid_yaml: str, code: int
) -> None:
    """2 is krkn's own health check failing. 1 with a score is a target that never recovered."""
    _scenario(results, 0, 1, 60, returncode=code)
    (record,) = _record(results, _watch(valid_yaml))
    assert record.verdict is Verdict.HELD


def test_several_watches_can_cover_one_long_search(results: Path, valid_yaml: str) -> None:
    _scenario(results, 0, 1, 60)
    _scenario(results, 1, 300, 360)
    first = _watch(valid_yaml, seconds=100)
    second = _watch(valid_yaml).model_copy(
        update={"run_id": "watch0000002", "started_at": START + timedelta(seconds=200)}
    )
    records = _record(results, second, first)
    assert [r.verdict.value for r in records] == ["held", "held"]
    assert [r.scenario.watch_run_id for r in records if r.scenario] == [
        "watch0000001",
        "watch0000002",
    ]


def test_the_watches_must_be_of_one_experiment(results: Path, valid_yaml: str) -> None:
    _scenario(results, 0, 1, 60)
    other = _watch(valid_yaml.replace("Deleting", "Removing"))
    assert other.experiment != _watch(valid_yaml).experiment
    with pytest.raises(KrknAiError, match="same experiment"):
        _record(results, _watch(valid_yaml), other)


def test_a_scenario_does_not_settle_the_state_of_the_file(results: Path, valid_yaml: str) -> None:
    """The approval was for the watch. A later scenario that held must not hide a refuted one."""
    _scenario(results, 0, 1, 60)
    (record,) = _record(results, _watch(valid_yaml))
    assert record.file_hash is None
    assert record.lifecycle_state is None
    assert record.approved_by == "Ada"


def test_the_markdown_names_the_scenario(results: Path, valid_yaml: str) -> None:
    _scenario(results, 0, 1, 60)
    (record,) = _record(results, _watch(valid_yaml))
    text = render_markdown(record)
    assert "| Scenario | Krkn-AI scenario 0 (container-scenarios), generation 0 |" in text
    assert "`namespace=shop`" in text


# --- the command ----------------------------------------------------------------------


def _write_watch(tmp_path: Path, watch: RunResult) -> str:
    return str(write_report(watch, tmp_path / "watches")[0])


def test_the_command_writes_one_report_for_each_scenario(
    results: Path, tmp_path: Path, valid_yaml: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _scenario(results, 0, 1, 60)
    _scenario(results, 1, 62, 120)
    _scenario(results, 2, 62, 120, generation=1)
    watch = _write_watch(tmp_path, _watch(valid_yaml, failing=(80, 100)))
    out = tmp_path / "reports"
    command = ["krkn-ai", str(results), "--watch", watch, "--report-dir", str(out)]

    assert cli.main(command) == 0

    said = capsys.readouterr().out
    assert "scenario 0 (container-scenarios): held" in said
    assert "scenario 1 (container-scenarios): refuted" in said
    assert "scenario 2: reused the result of 1, so nothing ran" in said
    records, skipped = load_records(out)
    assert skipped == 0
    assert sorted(r["verdict"] for r in records) == ["held", "refuted"]

    # Again, for example after more generations: the same records, not more of them.
    assert cli.main([*command, "--json"]) == 0
    assert len(load_records(out)[0]) == 2
    rows = json.loads(capsys.readouterr().out)["scenarios"]
    assert [(r["scenario"], r["verdict"]) for r in rows] == [("0", "held"), ("1", "refuted")]


@pytest.mark.parametrize("kind", ["missing", "not-a-watch", "a-scenario"])
def test_the_command_refuses_a_report_that_is_not_a_watch(
    results: Path,
    tmp_path: Path,
    valid_yaml: str,
    kind: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _scenario(results, 0, 1, 60)
    watch = _watch(valid_yaml)
    path = str(tmp_path / "none.json")
    if kind == "not-a-watch":
        path = _write_watch(tmp_path, watch.model_copy(update={"engine": "kubernetes"}))
    elif kind == "a-scenario":
        path = _write_watch(tmp_path, _record(results, watch)[0])
    out = tmp_path / "reports"
    assert cli.main(["krkn-ai", str(results), "--watch", path, "--report-dir", str(out)]) == 2
    assert path in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize(
    ("given", "minutes"), [("+01:00", 60), ("-03:30", -210), ("Z", 0), ("+00:00", 0)]
)
def test_the_offset_is_read_as_in_a_timestamp(given: str, minutes: int) -> None:
    assert cli._utc_offset(given) == timedelta(minutes=minutes)


@pytest.mark.parametrize("given", ["1", "+1", "+25:00", "Europe/Paris", "+01:99"])
def test_an_offset_that_is_not_one_is_refused(
    results: Path, given: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit):
        cli.main(["krkn-ai", str(results), "--watch", "x", f"--utc-offset={given}"])
    assert "offset" in capsys.readouterr().err


# --- the example ----------------------------------------------------------------------


def test_the_example_config_polls_the_example_watch() -> None:
    example = Path(__file__).resolve().parents[2] / "examples" / "krkn-ai"
    watch = yaml.safe_load((example / "watch-search.tremor.yaml").read_text(encoding="utf-8"))
    config = yaml.safe_load((example / "krkn-ai.yaml").read_text(encoding="utf-8"))
    (check,) = config["health_checks"]["applications"]
    assert check["url"].endswith(f"/verdict/{watch['metadata']['name']}?require=steady")
    assert watch["spec"]["fault"]["type"] == "external"
