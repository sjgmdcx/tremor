from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from tremor import cli
from tremor.observe import VerdictState, serve_verdict
from tremor.report import render_markdown, write_report
from tremor.runner import RunStatus, Verdict, run_experiment
from tremor.schema import parse_experiment

from .fakes import FakeClock, FakeProber


def _observe(valid_yaml: str, prober: FakeProber) -> Any:
    clock = FakeClock()
    return run_experiment(
        parse_experiment(valid_yaml),
        None,
        prober=prober,
        observe=True,
        sleep=clock.sleep,
        clock=clock,
    )


def test_observe_run_is_held_without_injecting_anything(valid_yaml: str) -> None:
    result = _observe(valid_yaml, FakeProber())

    assert result.verdict is Verdict.HELD
    assert result.engine == "external"
    assert result.injection is None
    assert result.restore is None
    assert result.blast_radius_enforced is False


def test_observe_does_not_abort_when_an_abort_condition_trips(valid_yaml: str) -> None:
    # demo-responds has an abort condition at 2 consecutive failures. Observe mode must not abort.
    prober = FakeProber(script={"demo-responds": [True, False, False, False, False, False]})

    result = _observe(valid_yaml, prober)

    assert result.status is RunStatus.COMPLETED
    assert result.verdict is Verdict.REFUTED
    assert "abort_tripped" not in [s.value for s in result.symptoms]


def test_observe_failures_within_tolerance_still_hold(valid_yaml: str) -> None:
    # demo-responds tolerates 2 failures during the fault in the demo file.
    prober = FakeProber(script={"demo-responds": [True, False, True]})
    tolerant = valid_yaml.replace(
        "    - name: demo-responds\n      type: http\n",
        "    - name: demo-responds\n      type: http\n      toleratedFailures: 5\n",
    ).replace("consecutiveFailures: 2", "consecutiveFailures: 9")
    assert "toleratedFailures: 5" in tolerant

    result = _observe(tolerant, prober)

    assert result.verdict is Verdict.HELD


def test_verdict_state_refutes_and_serves_503(valid_yaml: str) -> None:
    exp = parse_experiment(valid_yaml)
    state = VerdictState(exp)
    assert state.status() == (200, {"verdict": "running", "experiment": exp.metadata.name})

    for _ in range(3):
        state.add(_probe_result(False))

    code, body = state.status()
    assert code == 503
    assert body["verdict"] == "refuted"


def _probe_result(ok: bool) -> Any:
    from datetime import datetime, timezone

    from tremor.runner import ProbeResult

    return ProbeResult(
        name="demo-responds",
        type="http",
        phase="during",
        ok=ok,
        detail="ok" if ok else "scripted failure",
        symptom=None,
        at=datetime.now(timezone.utc),
        elapsed_seconds=1.0,
    )


def test_endpoint_returns_200_then_503(valid_yaml: str) -> None:
    state = VerdictState(parse_experiment(valid_yaml))
    server = serve_verdict(state, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/verdict"
    try:
        with urllib.request.urlopen(url, timeout=5) as ok:
            assert ok.status == 200
            assert json.loads(ok.read())["verdict"] == "running"

        for _ in range(3):
            state.add(_probe_result(False))
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(url, timeout=5)
        assert refused.value.code == 503

        with pytest.raises(urllib.error.HTTPError) as missing:
            urllib.request.urlopen(url.replace("/verdict", "/other"), timeout=5)  # noqa: S310
        assert missing.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


def test_steady_is_about_the_latest_checks_and_not_the_whole_run(valid_yaml: str) -> None:
    exp = parse_experiment(valid_yaml)
    state = VerdictState(exp)
    assert state.status("steady")[0] == 503  # nothing checked yet
    others = [p.name for p in exp.steady_state.probes if p.name != "demo-responds"]
    for name in others:
        state.add(_probe_result(True).model_copy(update={"name": name}))
    state.add(_probe_result(True))
    assert state.status("steady") == (
        200,
        {"verdict": "running", "experiment": exp.metadata.name, "steady": True},
    )
    for _ in range(3):
        state.add(_probe_result(False))
    code, body = state.status("steady")
    assert (code, body["verdict"], body["steady"]) == (503, "refuted", False)
    state.add(_probe_result(True))
    code, body = state.status("steady")
    assert (code, body["verdict"], body["steady"]) == (200, "refuted", True)
    assert state.status()[0] == 503
    state.finish("refuted")
    assert state.status("steady")[0] == 503


def test_the_endpoint_takes_steady_and_no_other_requirement(valid_yaml: str) -> None:
    exp = parse_experiment(valid_yaml)
    state = VerdictState(exp)
    server = serve_verdict(state, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/verdict"

    def code(query: str) -> int:
        try:
            with urllib.request.urlopen(url + query, timeout=5) as answer:  # noqa: S310
                return int(answer.status)
        except urllib.error.HTTPError as exc:
            return exc.code

    try:
        assert code("?require=steady") == 503
        for probe in exp.steady_state.probes:
            state.add(_probe_result(True).model_copy(update={"name": probe.name}))
        assert code("?require=steady") == 200
        assert code("") == 200
        # Ignoring a mistyped requirement would pass where the check was meant to fail.
        for wrong in ("?require=stedy", "?require=", "?require=steady&require=held"):
            assert code(wrong) == 400
    finally:
        server.shutdown()
        server.server_close()


def test_observe_report_says_the_blast_radius_is_unenforced(
    valid_yaml: str, tmp_path: Path
) -> None:
    result = _observe(valid_yaml, FakeProber())

    json_path, md_path = write_report(result, tmp_path)

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["blastRadiusEnforced"] is False
    assert "did not enforce the blast radius" in md_path.read_text(encoding="utf-8")


def test_push_runs_are_marked_enforced(valid_yaml: str) -> None:
    from tremor.engines.base import RestoreResult  # noqa: F401  (import check)
    from tremor.runner import run_experiment as run

    from .fakes import FakeEngine

    clock = FakeClock()
    result = run(
        parse_experiment(valid_yaml),
        FakeEngine(),
        prober=FakeProber(),
        sleep=clock.sleep,
        clock=clock,
    )

    assert result.blast_radius_enforced is True
    assert "did not enforce the blast radius" not in render_markdown(result)


def test_cli_observe_exits_zero_when_held(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "build_prober", lambda *_: FakeProber())
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    out = tmp_path / "reports"

    code = cli.main(["observe", str(experiment_file), "--report-dir", str(out)])

    assert code == 0
    (report,) = out.rglob("report.json")
    assert json.loads(report.read_text(encoding="utf-8"))["engine"] == "external"


def test_cli_observe_exits_one_when_refuted(
    experiment_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # First outcome (before) passes, then every during check fails, and the last outcome repeats.
    prober = FakeProber(script={"demo-responds": [True, False]})
    monkeypatch.setattr(cli, "build_prober", lambda *_: prober)
    clock = FakeClock()
    monkeypatch.setattr(cli, "_sleep", clock.sleep)
    monkeypatch.setattr(cli, "_clock", clock)
    out = tmp_path / "reports"
    text = experiment_file.read_text(encoding="utf-8").replace(
        "consecutiveFailures: 2", "consecutiveFailures: 99"
    )
    experiment_file.write_text(text, encoding="utf-8")

    code = cli.main(["observe", str(experiment_file), "--report-dir", str(out)])

    assert code == 1
