"""``tremor init``: starter experiments for one workload."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import cli
from tremor.resources import api_version
from tremor.schema import Experiment, load_experiment

URL = "http://checkout.shop.svc.cluster.local:8080/healthz"


def _init(tmp_path: Path, kind: str, *extra: str, replicas: int = 4) -> int:
    argv = ["init", kind, "checkout", "--namespace", "shop", "--replicas", str(replicas)]
    return cli.main([*argv, "--dir", str(tmp_path / "experiments"), *extra])


def _files(tmp_path: Path) -> dict[str, Path]:
    return {p.stem: p for p in (tmp_path / "experiments/shop/checkout").glob("*.yaml")}


def _made(
    tmp_path: Path, kind: str, *extra: str, replicas: int = 4
) -> dict[str, tuple[dict[str, Any], Experiment]]:
    assert _init(tmp_path, kind, *extra, replicas=replicas) == 0
    return {
        case: (yaml.safe_load(path.read_text(encoding="utf-8")), load_experiment(path))
        for case, path in _files(tmp_path).items()
    }


NATIVE = {
    "web": {"loses-a-pod", "loses-half-its-pods", "restarts"},
    "worker": {"loses-a-pod", "loses-half-its-pods", "restarts"},
    "stateful": {"loses-a-pod", "restarts"},
}
CHAOS_MESH = {
    "web": {"loses-a-pod", "loses-half-its-pods", "has-a-slow-pod", "has-a-busy-cpu"},
    "worker": {"loses-a-pod", "loses-half-its-pods", "has-a-pod-cut-off", "has-a-busy-cpu"},
    "stateful": {"loses-a-pod", "has-a-pod-cut-off", "has-a-busy-cpu"},
}


@pytest.mark.parametrize("kind", ["web", "worker", "stateful"])
@pytest.mark.parametrize(
    ("engine", "expected"), [("kubernetes", NATIVE), ("chaos-mesh", CHAOS_MESH)]
)
def test_each_type_gets_experiments_its_engine_can_run(
    tmp_path: Path, kind: str, engine: str, expected: dict[str, set[str]]
) -> None:
    from tremor.schema import is_in_pod_fault, is_workload_fault

    made = _made(tmp_path, kind, "--engine", engine, "--url", URL)
    assert set(made) == expected[kind]
    for case, (doc, exp) in made.items():
        assert doc["apiVersion"] == api_version()
        assert doc["kind"] == "Experiment"
        assert doc["metadata"] == {"name": f"shop-checkout-{case}", "namespace": "tremor-system"}
        ref = exp.blast_radius.workload_ref
        assert ref is not None
        assert ref.kind == ("StatefulSet" if kind == "stateful" else "Deployment")
        assert (ref.name, exp.blast_radius.namespace) == ("checkout", "shop")
        assert exp.blast_radius.pod_disruption_budgets == "respect"
        assert {a.probe for a in exp.abort_conditions} == {p.name for p in exp.steady_state.probes}
        assert is_workload_fault(exp) <= (engine == "kubernetes")
        assert is_in_pod_fault(exp) <= (engine == "chaos-mesh")


def test_a_url_becomes_an_http_probe_and_its_host_is_allowed(tmp_path: Path) -> None:
    for _, exp in _made(tmp_path, "web", "--url", URL).values():
        assert exp.steady_state.allowed_hosts == ["checkout.shop.svc.cluster.local"]
        assert [(p.type, getattr(p, "url", None)) for p in exp.steady_state.probes] == [
            ("http", URL),
            ("kubernetes", None),
        ]


def test_without_a_url_only_kubernetes_is_asked_and_the_file_says_what_is_missing(
    tmp_path: Path,
) -> None:
    for _, exp in _made(tmp_path, "worker").values():
        assert exp.steady_state.allowed_hosts == []
        assert [p.type for p in exp.steady_state.probes] == ["kubernetes"]
    for path in _files(tmp_path).values():
        assert "type: prometheus" in path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("replicas", "case", "max_pods", "at_least"),
    [
        (2, "loses-a-pod", 1, 1),
        (5, "loses-a-pod", 1, 4),
        (5, "loses-half-its-pods", 2, 3),
        (3, "restarts", 3, 2),
        (8, "restarts", 8, 6),  # a Deployment may take a quarter down by default
    ],
)
def test_limits_follow_the_replicas(
    tmp_path: Path, replicas: int, case: str, max_pods: int, at_least: int
) -> None:
    _, exp = _made(tmp_path, "worker", replicas=replicas)[case]
    assert exp.blast_radius.max_pods == max_pods
    (probe,) = exp.steady_state.probes
    assert getattr(probe, "threshold", None) == at_least


def test_a_statefulset_restarts_one_pod_at_a_time(tmp_path: Path) -> None:
    _, exp = _made(tmp_path, "stateful", replicas=8)["restarts"]
    (probe,) = exp.steady_state.probes
    assert getattr(probe, "threshold", None) == 7


@pytest.mark.parametrize("engine", ["kubernetes", "chaos-mesh"])
def test_a_stateful_pod_is_never_force_deleted(tmp_path: Path, engine: str) -> None:
    """Zero lets its replacement start while the old pod still writes. Chaos Mesh uses
    zero when no grace period is given."""
    _, exp = _made(tmp_path, "stateful", "--engine", engine)["loses-a-pod"]
    assert getattr(exp.fault, "grace_period_seconds", None) == 30


@pytest.mark.parametrize(
    ("replicas", "left_out"),
    [(3, "loses-half-its-pods"), (11, "restarts"), (22, "loses-half-its-pods")],
)
def test_an_experiment_that_could_not_run_is_left_out_with_the_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], replicas: int, left_out: str
) -> None:
    assert left_out not in _made(tmp_path, "worker", replicas=replicas)
    assert f"left out {left_out}: " in capsys.readouterr().out


def test_the_engine_comes_from_the_tool_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "tremor.yaml"
    config.write_text("runner: {engine: chaos-mesh}\n", encoding="utf-8")
    config.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(config))
    assert set(_made(tmp_path, "worker")) == CHAOS_MESH["worker"]


def test_the_container_is_named_for_cpu_stress(tmp_path: Path) -> None:
    extra = ("--engine", "chaos-mesh", "--container", "app")
    _, exp = _made(tmp_path, "worker", *extra)["has-a-busy-cpu"]
    assert getattr(exp.fault, "container", None) == "app"


def test_files_use_the_configured_api_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tremor.apigroup import reset_cache

    monkeypatch.setenv("TREMOR_API_GROUP", "chaos.acme.example")
    reset_cache()
    made = _made(tmp_path, "worker", "--runner-namespace", "chaos")
    assert {d["apiVersion"] for d, _ in made.values()} == {"chaos.acme.example/v1alpha1"}
    assert {d["metadata"]["namespace"] for d, _ in made.values()} == {"chaos"}
    assert "kubectl label namespace shop chaos.acme.example/chaos=allowed" in (
        capsys.readouterr().out
    )


@pytest.mark.parametrize(
    ("engine", "faults"),
    [
        ("kubernetes", {"podDelete", "rolloutRestart"}),
        ("chaos-mesh", {"podDeleteChaosMesh", "network", "podStress"}),
    ],
)
def test_the_output_has_the_helm_values_the_runner_needs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], engine: str, faults: set[str]
) -> None:
    _made(tmp_path, "web", "--engine", engine, "--url", URL)
    out = capsys.readouterr().out
    values = yaml.safe_load(out[out.index("faults:") : out.index("\n\n", out.index("faults:"))])
    assert values["faults"] == {name: {"namespaces": ["shop"]} for name in faults}
    assert values["probes"] == {"kubernetes": {"namespaces": ["shop"]}}
    chart = Path(__file__).parents[2] / "deploy/helm/tremor/values.yaml"
    assert faults <= set(yaml.safe_load(chart.read_text(encoding="utf-8"))["faults"])
    assert "networkPolicy.job.extraEgress" in out
    assert "checkout.shop.svc.cluster.local port 8080" in out


def test_existing_files_are_never_overwritten(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _init(tmp_path, "worker") == 0
    kept = _files(tmp_path)["restarts"]
    kept.write_text("edited", encoding="utf-8")
    _files(tmp_path)["loses-a-pod"].unlink()
    capsys.readouterr()
    assert _init(tmp_path, "worker") == 2
    assert kept.read_text(encoding="utf-8") == "edited"
    assert "loses-a-pod" not in _files(tmp_path)
    assert "restarts.yaml" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("extra", "said"),
    [
        (("--namespace", "kube-system"), "protected"),
        (("--namespace", "Shop"), "namespace"),
        (("--replicas", "1"), "at least 2"),
        (("--url", "ftp://checkout/"), "http or https"),
        (("--url", "http://user:pw@checkout/"), "credentials"),
        (("--runner-namespace", "a/b"), "runner-namespace"),
        (("--engine", "chaos-mesh", "--container", "a b"), "container"),
    ],
)
def test_bad_input_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], extra: tuple[str, ...], said: str
) -> None:
    assert _init(tmp_path, "worker", *extra) == 2
    assert said in capsys.readouterr().err
    assert not (tmp_path / "experiments").exists()


def test_a_web_workload_needs_a_url(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _init(tmp_path, "web") == 2
    assert "--url" in capsys.readouterr().err


def test_a_protected_namespace_in_the_tool_config_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "tremor.yaml"
    config.write_text("protectedNamespaces: [shop]\n", encoding="utf-8")
    config.chmod(0o600)
    monkeypatch.setenv("TREMOR_CONFIG", str(config))
    assert _init(tmp_path, "worker") == 2
    assert "protected" in capsys.readouterr().err


def test_awkward_names_stay_strings_and_fit(tmp_path: Path) -> None:
    long = "a" * 50
    argv = ["--dir", str(tmp_path), "--replicas", "4", "--url", 'http://h/?q="a: b" #c']
    assert cli.main(["init", "web", "123", "--namespace", "1e5", *argv]) == 0
    assert cli.main(["init", "web", f"{long}.v2", "--namespace", long, *argv]) == 0
    names = set()
    for path in tmp_path.rglob("*.yaml"):
        exp = load_experiment(path)
        names.add(exp.metadata.name)
        assert getattr(exp.steady_state.probes[0], "url", None) == argv[-1]
    assert len(names) == 6
    assert load_experiment(tmp_path / "1e5/123/restarts.yaml").blast_radius.namespace == "1e5"


def test_generated_text_is_readable(tmp_path: Path) -> None:
    _init(tmp_path, "web", "--url", URL)
    for path in _files(tmp_path).values():
        text = path.read_text(encoding="utf-8")
        assert text.startswith("# ")
        assert max(map(len, text.splitlines())) <= 100
        assert text.endswith("\n")
        assert "\u2014" not in text


def test_manifests_can_move_them_to_another_group(tmp_path: Path) -> None:
    from tremor import manifests

    _init(tmp_path, "worker")
    changed = manifests.stale_files(
        tmp_path, "chaos.acme.example", experiments=[Path("experiments")]
    )
    assert len([p for p in changed if p.parts[0] == "experiments"]) == 3
