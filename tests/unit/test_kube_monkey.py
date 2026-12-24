"""``tremor kube-monkey``: turn kube-monkey's labels into Tremor experiments."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.resources import api_version
from tremor.schema import Experiment, load_experiment


def _workload(
    name: str = "checkout",
    *,
    kind: str = "Deployment",
    namespace: str | None = "shop",
    replicas: int | None = 4,
    template: dict[str, str] | None = None,
    **labels: str,
) -> dict[str, Any]:
    """``labels`` are kube-monkey's, with ``_`` for ``-``. The pods get the first two."""
    found = {"enabled": "enabled", "identifier": name, "mtbf": "3", **labels}
    marked = {f"kube-monkey/{k.replace('_', '-')}": v for k, v in found.items()}
    pods = {k: marked[k] for k in ("kube-monkey/enabled", "kube-monkey/identifier")}
    spec: dict[str, Any] = {
        "template": {"metadata": {"labels": pods if template is None else template}}
    }
    if replicas is not None:
        spec["replicas"] = replicas
    meta: dict[str, Any] = {"name": name, "labels": marked}
    if namespace is not None:
        meta["namespace"] = namespace
    return {"apiVersion": "apps/v1", "kind": kind, "metadata": meta, "spec": spec}


def _convert(tmp_path: Path, *documents: dict[str, Any], extra: tuple[str, ...] = ()) -> int:
    source = tmp_path / "workloads.yaml"
    source.write_text(yaml.safe_dump_all(documents), encoding="utf-8")
    return cli.main(["kube-monkey", str(source), "--dir", str(tmp_path / "out"), *extra])


def _made(tmp_path: Path) -> dict[str, Experiment]:
    return {
        str(p.relative_to(tmp_path / "out")): load_experiment(p)
        for p in sorted((tmp_path / "out").rglob("*.yaml"))
    }


def _one(tmp_path: Path, workload: dict[str, Any], *extra: str) -> Experiment:
    assert _convert(tmp_path, workload, extra=extra) == 0
    (experiment,) = _made(tmp_path).values()
    return experiment


def test_a_workload_becomes_an_experiment_on_a_random_schedule(tmp_path: Path) -> None:
    assert _convert(tmp_path, _workload()) == 0
    path = tmp_path / "out/shop/checkout/loses-pods-at-random.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert doc["apiVersion"] == api_version()
    assert doc["metadata"]["namespace"] == "tremor-system"
    exp = load_experiment(path)
    assert exp.fault.type == "pod-delete"
    br = exp.blast_radius
    assert br.workload_ref is not None
    assert (br.workload_ref.kind, br.workload_ref.name) == ("Deployment", "checkout")
    assert (br.namespace, br.max_pods, br.percent) == ("shop", 1, None)
    assert br.opt_in_label == "kube-monkey/enabled=enabled"
    assert exp.schedule is not None
    times = exp.schedule.random
    assert times is not None
    assert (times.start, times.end, times.one_day_in, times.runs_per_day) == (
        "10:00",
        "16:00",
        3,
        1,
    )
    assert times.days == ["mon", "tue", "wed", "thu", "fri"]
    (probe,) = exp.steady_state.probes
    assert (probe.type, getattr(probe, "threshold", None)) == ("kubernetes", 3)


def test_the_window_is_an_option(tmp_path: Path) -> None:
    exp = _one(
        tmp_path, _workload(), "--start", "09:30", "--end", "17:00", "--time-zone", "Europe/Dublin"
    )
    assert exp.schedule is not None
    assert exp.schedule.random is not None
    assert (exp.schedule.random.start, exp.schedule.random.end) == ("09:30", "17:00")
    assert exp.schedule.time_zone == "Europe/Dublin"


@pytest.mark.parametrize(
    ("labels", "max_pods", "percent", "stay"),
    [
        ({"kill_mode": "fixed", "kill_value": "2"}, 2, None, 2),
        ({"kill_mode": "fixed-percent", "kill_value": "50"}, 2, 50, 2),
        ({"kill_mode": "random-max-percent", "kill_value": "75"}, 3, 75, 1),
    ],
)
def test_kill_modes(
    tmp_path: Path, labels: Any, max_pods: int, percent: int | None, stay: int
) -> None:
    exp = _one(tmp_path, _workload("checkout", **labels))
    assert (exp.blast_radius.max_pods, exp.blast_radius.percent) == (max_pods, percent)
    assert getattr(exp.steady_state.probes[0], "threshold", None) == stay


def test_a_random_share_says_that_it_is_now_a_fixed_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _one(tmp_path, _workload(kill_mode="random-max-percent", kill_value="50"))
    assert "at random, up to 50%" in capsys.readouterr().out


def test_pods_marked_only_by_identifier_opt_in_by_it(tmp_path: Path) -> None:
    exp = _one(tmp_path, _workload(template={"kube-monkey/identifier": "checkout"}))
    assert exp.blast_radius.opt_in_label == "kube-monkey/identifier=checkout"


@pytest.mark.parametrize(
    ("workload", "why"),
    [
        (_workload(kill_mode="kill-all"), "every pod"),
        (_workload(kill_mode="fixed", kill_value="4"), "every pod"),
        (_workload(kill_mode="fixed-percent", kill_value="10"), "less than one pod"),
        (_workload(kill_mode="fixed", kill_value="many"), "kill-value"),
        (_workload(kill_mode="fixed", kill_value="11", replicas=30), "limit of 10"),
        (_workload(kill_mode="nuke"), "kill-mode"),
        (_workload(mtbf="0"), "mtbf"),
        (_workload(mtbf="soon"), "mtbf"),
        (_workload(replicas=1), "one replica"),
        (_workload(replicas=None), "does not say how many replicas"),
        (_workload(kind="DaemonSet", replicas=None), "DaemonSet"),
        (_workload(template={}), "no kube-monkey label on its pods"),
        (_workload(namespace=None), "no namespace"),
        (_workload(namespace="kube-system"), "protected"),
    ],
)
def test_what_cannot_be_converted_is_left_out_and_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], workload: dict[str, Any], why: str
) -> None:
    assert _convert(tmp_path, workload, _workload("cart")) == 1
    assert list(_made(tmp_path)) == ["shop/cart/loses-pods-at-random.yaml"]
    out = capsys.readouterr().out
    assert "left out" in out
    assert why in out


def test_workloads_that_did_not_opt_in_are_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    others = [_workload("db", enabled="disabled"), {"kind": "Service", "metadata": {"name": "x"}}]
    assert _convert(tmp_path, *others) == 2
    assert "no workload" in capsys.readouterr().err


def test_a_kubectl_list_on_standard_input(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listing = {"apiVersion": "v1", "kind": "List", "items": [_workload(), _workload("cart")]}
    monkeypatch.setattr("sys.stdin", io.StringIO(yaml.safe_dump(listing)))
    assert cli.main(["kube-monkey", "-", "--dir", str(tmp_path / "out")]) == 0
    assert len(_made(tmp_path)) == 2


def test_nothing_is_overwritten(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _convert(tmp_path, _workload()) == 0
    assert _convert(tmp_path, _workload(), _workload("cart")) == 2
    assert "already there" in capsys.readouterr().err
    assert len(_made(tmp_path)) == 1


@pytest.mark.parametrize("text", ["{", "just words", "- 1"])
def test_a_file_that_is_not_manifests_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    source = tmp_path / "bad.yaml"
    source.write_text(text, encoding="utf-8")
    assert cli.main(["kube-monkey", str(source), "--dir", str(tmp_path / "out")]) == 2
    assert "nothing was written" in capsys.readouterr().err


def test_a_bad_window_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _convert(tmp_path, _workload(), extra=("--start", "17:00")) == 2
    assert "end must be later than start" in capsys.readouterr().err
