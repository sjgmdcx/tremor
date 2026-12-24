"""What each engine declares, how engines load, and which one a fault gets."""

from __future__ import annotations

import dataclasses
from importlib.metadata import EntryPoint
from typing import Any

import pytest
import yaml

from tremor.engines import registry as reg
from tremor.engines.base import BUILTIN_ENGINES, EngineError
from tremor.engines.registry import (
    EngineChoice,
    EngineChoiceError,
    EngineLoadError,
    EngineRegistry,
    EngineSpec,
    FaultSupport,
    asked_fields,
    choose_engine,
)
from tremor.schema import FAULT_MODELS, Experiment, experiment_from_document
from tremor.toolconfig import ToolConfig

from . import plugin_engine

PLUGIN = "tests.unit.plugin_engine:ENGINE"
LATENCY = {"type": "network-latency", "latency": "200ms"}
SCALE = {
    "type": "scale-down",
    "workload": {"kind": "Deployment", "name": "demo"},
    "replicas": 1,
}


def _exp(valid_yaml: str, fault: dict[str, Any] | None = None, **radius: Any) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    if fault is not None:
        data["fault"] = fault
    data["blastRadius"].update(radius)
    return experiment_from_document(data)


def _config(**engines: Any) -> ToolConfig:
    return ToolConfig.model_validate({"engines": engines})


def _choose(exp: Experiment, config: ToolConfig | None = None, **kwargs: Any) -> EngineChoice:
    return choose_engine(exp, config or ToolConfig(), **kwargs)


@pytest.fixture
def entry_points(monkeypatch: pytest.MonkeyPatch) -> list[EntryPoint]:
    found: list[EntryPoint] = []
    monkeypatch.setattr(reg, "_entry_points", lambda: list(found))
    return found


def _entry(name: str, value: str = PLUGIN) -> EntryPoint:
    return EntryPoint(name=name, value=value, group=reg.ENTRY_POINT_GROUP)


# --- declarations ---------------------------------------------------------------------


def test_the_built_in_engines_are_registered() -> None:
    registry = EngineRegistry(ToolConfig())
    assert registry.names() == sorted(BUILTIN_ENGINES)
    for name in BUILTIN_ENGINES:
        assert registry.load(name).name == name


def test_every_fault_tremor_injects_has_an_engine() -> None:
    registry = EngineRegistry(ToolConfig())
    covered = {t for name in registry.names() for t in registry.load(name).faults}
    assert covered == set(FAULT_MODELS) - {"external"}


def test_every_schema_field_is_honoured_by_some_engine() -> None:
    """A field added to the schema must be declared, or every run that uses it is refused."""
    registry = EngineRegistry(ToolConfig())
    specs = [registry.load(name) for name in registry.names()]
    for fault_type in set(FAULT_MODELS) - {"external"}:
        declared: set[str] = set()
        for spec in specs:
            if fault_type in spec.faults:
                declared |= spec.faults[fault_type].fields
        assert declared == reg.known_fields(fault_type), fault_type


def test_a_pod_delete_heals_and_cannot_be_halted() -> None:
    registry = EngineRegistry(ToolConfig())
    for name in ("kubernetes", "chaos-mesh"):
        support = registry.load(name).faults["pod-delete"]
        assert (support.halt, support.undo) == (False, "heals")
    assert registry.load("chaos-mesh").faults["network-loss"].undo == "reverts"


def test_an_http_fault_relies_on_no_limit_on_pods(valid_yaml: str) -> None:
    """It hits requests, so nothing about picking pods can be honoured."""
    delay = {"type": "http-delay", "delay": "1s", "percent": 10, "service": "web"}
    asked = asked_fields(_exp(valid_yaml, delay))
    assert asked == ["blastRadius.labelSelector", "fault.delay", "fault.percent", "fault.service"]
    known = reg.known_fields("http-delay")
    assert {f for f in known if f.startswith("blastRadius.")} == {
        "blastRadius.labelSelector",
        "blastRadius.workloadRef",
    }


def test_asked_fields_are_what_the_experiment_relies_on(valid_yaml: str) -> None:
    exp = _exp(valid_yaml, {**LATENCY, "peer": {"labelSelector": "app=db"}}, percent=50)
    assert asked_fields(exp) == [
        "blastRadius.labelSelector",
        "blastRadius.maxPods",
        "blastRadius.percent",
        "fault.latency",
        "fault.peer.labelSelector",
    ]


def test_a_default_that_limits_the_fault_is_asked_for_too(valid_yaml: str) -> None:
    """Nobody wrote podDisruptionBudgets, but they rely on it all the same."""
    assert "blastRadius.podDisruptionBudgets" in asked_fields(_exp(valid_yaml))
    ignored = _exp(valid_yaml, podDisruptionBudgets="ignore")
    assert "blastRadius.podDisruptionBudgets" not in asked_fields(ignored)


def test_envoy_gateway_faults_a_route_and_not_a_service(valid_yaml: str) -> None:
    fault = {"type": "http-delay", "delay": "200ms", "percent": 10}
    route = {**fault, "route": {"kind": "HTTPRoute", "name": "shop"}}
    choice = _choose(_exp(valid_yaml, route), flag="envoy-gateway")
    assert (choice.support.halt, choice.support.undo) == (True, "reverts")
    with pytest.raises(EngineChoiceError, match=r"cannot honour fault\.service"):
        _choose(_exp(valid_yaml, {**fault, "service": "shop"}), flag="envoy-gateway")


# --- loading --------------------------------------------------------------------------


def test_an_engine_loads_from_the_fork_config() -> None:
    registry = EngineRegistry(_config(load={"acme": PLUGIN}))
    assert "acme" in registry.names()
    assert registry.load("acme") is plugin_engine.ENGINE


def test_an_engine_loads_from_an_entry_point(entry_points: list[EntryPoint]) -> None:
    entry_points.append(_entry("acme"))
    assert EngineRegistry(ToolConfig()).load("acme") is plugin_engine.ENGINE


def test_a_broken_engine_does_not_stop_the_others(
    entry_points: list[EntryPoint], valid_yaml: str
) -> None:
    entry_points.append(_entry("broken", "no.such.module:ENGINE"))
    registry = EngineRegistry(ToolConfig())
    with pytest.raises(EngineLoadError, match=r"broken.*no\.such"):
        registry.load("broken")
    assert _choose(_exp(valid_yaml)).name == "kubernetes"


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("tests.unit.plugin_engine:MISSING", "MISSING"),
        ("tests.unit.plugin_engine:NOT_AN_ENGINE", "EngineSpec"),
    ],
)
def test_what_loads_must_be_an_engine_spec(target: str, message: str) -> None:
    with pytest.raises(EngineLoadError, match=message):
        EngineRegistry(_config(load={"acme": target})).load("acme")


def test_an_engine_must_carry_the_name_it_is_registered_under() -> None:
    with pytest.raises(EngineLoadError, match="calls itself 'acme'"):
        EngineRegistry(_config(load={"other": PLUGIN})).load("other")


def test_an_engine_cannot_replace_a_built_in_one(entry_points: list[EntryPoint]) -> None:
    entry_points.append(_entry("chaos-mesh"))
    registry = EngineRegistry(ToolConfig())
    assert registry.load("chaos-mesh") is not plugin_engine.ENGINE
    (ignored,) = registry.ignored()
    assert "chaos-mesh from package" in ignored


def test_two_engines_with_one_name_are_refused(entry_points: list[EntryPoint]) -> None:
    entry_points.append(_entry("acme"))
    with pytest.raises(EngineLoadError, match="more than once"):
        EngineRegistry(_config(load={"acme": PLUGIN})).load("acme")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"api_version": 99}, "engine API 99"),
        ({"faults": {}}, "no fault types"),
        ({"undoers": {}}, "undoers"),
        (
            {"faults": {"warp": FaultSupport(fields=frozenset(), halt=True, undo="heals")}},
            "'warp'",
        ),
        (
            {
                "faults": {
                    "pod-delete": FaultSupport(
                        fields=frozenset({"fault.speed"}), halt=True, undo="heals"
                    )
                }
            },
            r"fault\.speed",
        ),
    ],
)
def test_a_declaration_that_cannot_be_right_is_refused(
    change: dict[str, Any], message: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec: EngineSpec = dataclasses.replace(plugin_engine.ENGINE, **change)
    monkeypatch.setattr(plugin_engine, "ENGINE", spec)
    with pytest.raises(EngineLoadError, match=message):
        EngineRegistry(_config(load={"acme": PLUGIN})).load("acme")


def test_an_unselected_engine_is_never_imported(
    entry_points: list[EntryPoint], valid_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry_points.append(_entry("acme"))
    monkeypatch.setattr(EntryPoint, "load", lambda self: pytest.fail("imported"))
    assert _choose(_exp(valid_yaml)).name == "kubernetes"


# --- the order ------------------------------------------------------------------------


def test_the_order_is_pin_flag_prefer_default_native(valid_yaml: str) -> None:
    pinned = _exp(valid_yaml, {"type": "pod-delete", "engine": "kubernetes"})
    plain = _exp(valid_yaml)
    config = _config(
        load={"acme": PLUGIN}, prefer={"pod-delete": "chaos-mesh"}, default="kubernetes"
    )
    assert _choose(pinned, config).chosen_by == "fault.engine"
    assert _choose(pinned, config).name == "kubernetes"
    flagged = _choose(plain, config, flag="kubernetes")
    assert (flagged.name, flagged.chosen_by) == ("kubernetes", "--engine")
    preferred = _choose(plain, config)
    assert (preferred.name, preferred.chosen_by) == ("chaos-mesh", "engines.prefer")
    defaulted = _choose(plain, _config(default="chaos-mesh"))
    assert (defaulted.name, defaulted.chosen_by) == ("chaos-mesh", "engines.default")
    native = _choose(plain)
    assert (native.name, native.chosen_by) == ("kubernetes", "built-in default")


def test_a_flag_cannot_overrule_a_pin(valid_yaml: str) -> None:
    pinned = _exp(valid_yaml, {"type": "pod-delete", "engine": "chaos-mesh"})
    assert _choose(pinned, flag="chaos-mesh").name == "chaos-mesh"
    with pytest.raises(EngineChoiceError, match=r"pins.*chaos-mesh.*--engine kubernetes"):
        _choose(pinned, flag="kubernetes")


def test_the_default_leaves_faults_it_cannot_run_to_the_native_engine(valid_yaml: str) -> None:
    chosen = _choose(_exp(valid_yaml, SCALE), _config(default="chaos-mesh"))
    assert (chosen.name, chosen.chosen_by) == ("kubernetes", "built-in default")


def test_the_in_cluster_runner_has_its_own_default(valid_yaml: str) -> None:
    config = ToolConfig.model_validate(
        {"runner": {"engine": "chaos-mesh"}, "engines": {"default": "kubernetes"}}
    )
    exp = _exp(valid_yaml, LATENCY)
    chosen = _choose(exp, config, in_cluster=True)
    assert (chosen.name, chosen.chosen_by) == ("chaos-mesh", "runner.engine")
    with pytest.raises(EngineChoiceError):
        _choose(exp, config)


# --- unsupported pairs ----------------------------------------------------------------


def test_a_fault_the_named_engine_lacks_is_refused(valid_yaml: str) -> None:
    with pytest.raises(EngineChoiceError, match="chaos-mesh engine cannot run scale-down") as exc:
        _choose(_exp(valid_yaml, SCALE), flag="chaos-mesh")
    assert exc.value.named
    assert "kubernetes" in str(exc.value)


def test_no_engine_is_picked_for_you_if_the_native_one_cannot(valid_yaml: str) -> None:
    with pytest.raises(EngineChoiceError, match="--engine chaos-mesh") as exc:
        _choose(_exp(valid_yaml, LATENCY))
    assert not exc.value.named


def test_litmus_is_offered_where_chaos_mesh_is_not_wanted(valid_yaml: str) -> None:
    config = _config(allowed=["kubernetes", "litmus"])
    with pytest.raises(EngineChoiceError, match="--engine litmus") as exc:
        _choose(_exp(valid_yaml, LATENCY), config)
    assert "chaos-mesh" not in str(exc.value)
    assert _choose(_exp(valid_yaml, LATENCY), config, flag="litmus").name == "litmus"


def test_a_litmus_default_leaves_pod_delete_to_the_native_engine(valid_yaml: str) -> None:
    assert _choose(_exp(valid_yaml), _config(default="litmus")).name == "kubernetes"


def test_a_partition_through_litmus_is_refused_with_the_nearest_thing(valid_yaml: str) -> None:
    with pytest.raises(EngineChoiceError, match=r"network-loss with percent: 100"):
        _choose(_exp(valid_yaml, {"type": "network-partition"}), flag="litmus")


def test_litmus_takes_selectors_chaos_mesh_cannot(valid_yaml: str) -> None:
    exp = _exp(valid_yaml, LATENCY, labelSelector="app in (a,b)")
    assert _choose(exp, flag="litmus").name == "litmus"


def test_a_field_the_engine_would_ignore_is_refused(valid_yaml: str) -> None:
    config = _config(load={"acme": PLUGIN})
    assert _choose(_exp(valid_yaml, LATENCY), config, flag="acme").name == "acme"
    jittery = _exp(valid_yaml, {**LATENCY, "jitter": "50ms"}, percent=50)
    with pytest.raises(EngineChoiceError, match=r"blastRadius\.percent, fault\.jitter"):
        _choose(jittery, config, flag="acme")


def test_an_engine_that_skips_disruption_budgets_is_refused(valid_yaml: str) -> None:
    config = _config(load={"acme": PLUGIN})
    fault = {"type": "pod-delete"}
    with pytest.raises(EngineChoiceError, match="podDisruptionBudgets"):
        _choose(_exp(valid_yaml, fault), config, flag="acme")
    agreed = _exp(valid_yaml, fault, podDisruptionBudgets="ignore")
    assert _choose(agreed, config, flag="acme").name == "acme"


def test_an_engine_can_refuse_a_value_it_cannot_express(valid_yaml: str) -> None:
    with pytest.raises(EngineChoiceError, match="app in"):
        _choose(_exp(valid_yaml, LATENCY, labelSelector="app in (a,b)"), flag="chaos-mesh")


def test_an_unknown_engine_is_refused(valid_yaml: str) -> None:
    known = r"'nope'.*chaos-mesh, envoy-gateway, istio, kubernetes, litmus"
    with pytest.raises(EngineChoiceError, match=known):
        _choose(_exp(valid_yaml), flag="nope")


def test_only_allowed_engines_are_used(valid_yaml: str) -> None:
    config = _config(allowed=["chaos-mesh"])
    assert _choose(_exp(valid_yaml), config, flag="chaos-mesh").name == "chaos-mesh"
    for flag in ("kubernetes", None):
        with pytest.raises(EngineChoiceError, match=r"engines\.allowed") as exc:
            _choose(_exp(valid_yaml), config, flag=flag)
        assert exc.value.named


# --- building -------------------------------------------------------------------------


def test_an_engine_that_reverts_must_record_its_undo(
    valid_yaml: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from .fakes import FakeEngine

    spec = dataclasses.replace(plugin_engine.ENGINE, build=lambda request: FakeEngine(name="acme"))
    request = reg.EngineRequest(None, _exp(valid_yaml, LATENCY), ToolConfig())
    with pytest.raises(EngineError, match="set_undo_recorder"):
        spec.start(request)
    assert plugin_engine.ENGINE.start(request).name == "acme"


def test_an_engine_that_crashes_as_it_starts_is_an_engine_error(valid_yaml: str) -> None:
    def crash(request: reg.EngineRequest) -> Any:
        raise RuntimeError("no agent")

    spec = dataclasses.replace(plugin_engine.ENGINE, build=crash)
    with pytest.raises(EngineError, match="'acme' could not start: RuntimeError: no agent"):
        spec.start(reg.EngineRequest(None, _exp(valid_yaml, LATENCY), ToolConfig()))


# --- config ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("engines", "message"),
    [
        ({"load": {"kubernetes": PLUGIN}}, "built in"),
        ({"load": {"acme": "not a path"}}, "load"),
        ({"prefer": {"warp": "kubernetes"}}, "warp"),
        ({"prefer": {"external": "kubernetes"}}, "external"),
        ({"default": "chaos-mesh", "allowed": ["kubernetes"]}, "allowed"),
        ({"prefer": {"pod-delete": "chaos-mesh"}, "allowed": ["kubernetes"]}, "allowed"),
        ({"allowed": []}, "allowed"),
    ],
)
def test_engine_settings_that_cannot_work_are_refused(
    engines: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        _config(**engines)


def test_the_runner_engine_must_be_allowed() -> None:
    with pytest.raises(ValueError, match=r"runner\.engine"):
        ToolConfig.model_validate(
            {"runner": {"engine": "chaos-mesh"}, "engines": {"allowed": ["kubernetes"]}}
        )
