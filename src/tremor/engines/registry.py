"""What each engine can do, where engines come from, and which one a fault gets.

Every engine declares, for each fault type it can inject, the experiment fields it
honours, whether the fault can be stopped early, and how it is undone. Tremor checks an
experiment against that declaration before it contacts the cluster, so a setting an engine
would ignore is refused instead of dropped.

Engines come from three places:

1. Built in: :mod:`tremor.engines.builtin`.
2. ``engines.load`` in the tool config: a name and a ``module:attribute`` path.
3. The ``tremor.engines`` entry point group of any installed package.

The last two are imported only when something names them, so a broken one cannot stop a run
that does not use it. Built-in names cannot be taken over.

The engine is chosen for each fault, first match wins:

1. ``fault.engine`` in the experiment
2. ``--engine`` on the command line
3. ``engines.prefer`` in the tool config, by fault type
4. ``engines.default`` in the tool config (``runner.engine`` first for the in-cluster
   runner), unless that engine does not have the fault type
5. Tremor's own ``kubernetes`` engine

Nothing here looks for engines in the cluster, and no other engine is ever substituted for
one that cannot run the fault.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint, entry_points
from typing import TYPE_CHECKING, Any, Literal, get_args

from pydantic import BaseModel

from tremor.engines.base import BUILTIN_ENGINES, NATIVE_ENGINE, Engine, EngineError, RecordsUndo
from tremor.schema import (
    CONTROL_PLANE_FAULT_TYPES,
    FAULT_MODELS,
    NODE_FAULT_TYPES,
    POD_FAULT_TYPES,
    TRAFFIC_FAULT_TYPES,
    WORKLOAD_FAULT_TYPES,
    BlastRadius,
    Experiment,
    ExternalFault,
    Workload,
    takes_pods_down,
)

if TYPE_CHECKING:
    from tremor.ledger import Undoer
    from tremor.toolconfig import ToolConfig

ENTRY_POINT_GROUP = "tremor.engines"
#: Version of :class:`EngineSpec` and the engine protocols. Raised on any change that an
#: existing engine would not survive.
ENGINE_API = 1

#: ``reverts``: the engine takes its change back. ``heals``: the change is over at once and
#: Kubernetes replaces what was lost. ``none``: a person has to undo it.
UndoMethod = Literal["reverts", "heals", "none"]


class EngineLoadError(EngineError):
    """An engine is not there, or what is there cannot be used."""


class EngineChoiceError(EngineError):
    """No engine may run this experiment as written.

    ``named`` is False when nobody named an engine and the native one cannot do it: the
    experiment is sound, but needs an engine to be named before it can run.
    """

    def __init__(self, message: str, *, named: bool) -> None:
        super().__init__(message)
        self.named = named


@dataclass(frozen=True)
class FaultSupport:
    """How an engine handles one fault type."""

    #: Schema paths such as ``fault.jitter`` and ``blastRadius.percent``. An experiment that
    #: relies on any other is refused. See :func:`known_fields` for the choice.
    fields: frozenset[str]
    #: Whether an abort ends the fault, or it is already over by then.
    halt: bool
    undo: UndoMethod


@dataclass(frozen=True)
class EngineRequest:
    """What an engine is built for: one run."""

    #: Kubeconfig context. None is the current one, or the pod's service account.
    context: str | None
    experiment: Experiment
    config: ToolConfig
    #: Where Tremor keeps its own objects, such as the fault ledger.
    namespace: str = "default"


@dataclass(frozen=True)
class EngineSpec:
    """An engine's declaration. Importing it must not contact anything."""

    name: str
    #: What has to be in place before the engine works, for people choosing one.
    needs: str
    faults: Mapping[str, FaultSupport]
    build: Callable[[EngineRequest], Engine]
    #: Raises :class:`EngineError` for a value the engine cannot express. Contacts nothing.
    check: Callable[[Experiment], None] | None = None
    #: How ``tremor recover`` carries out each undo step after a run died, given the
    #: kubeconfig context. The engine records step ``x`` as kind ``<engine name>/x``.
    undoers: Mapping[str, Callable[[str | None], Undoer]] = field(default_factory=dict)
    #: For a fault type it lacks, what to use instead with this same engine.
    instead: Mapping[str, str] = field(default_factory=dict)
    api_version: int = ENGINE_API

    def start(self, request: EngineRequest) -> Engine:
        """Build the engine for one run, refusing one that breaks its own declaration."""
        try:
            engine = self.build(request)
        except EngineError:
            raise
        except Exception as exc:
            raise EngineError(
                f"engine {self.name!r} could not start: {type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(engine, Engine) or engine.name != self.name:
            raise EngineError(f"engine {self.name!r} built something that is not that engine")
        support = self.faults[request.experiment.fault.type]
        if support.undo == "reverts" and not isinstance(engine, RecordsUndo):
            raise EngineError(
                f"engine {self.name!r} reverts {request.experiment.fault.type} but has no "
                "set_undo_recorder, so the fault could not be undone if Tremor died"
            )
        return engine


# --- fields ---------------------------------------------------------------------------

_BUDGETED = WORKLOAD_FAULT_TYPES | {
    "pod-delete",
    "container-kill",
    "network-loss",
    "network-partition",
}


def _is_group(annotation: Any) -> type[BaseModel] | None:
    """The nested model whose fields count one by one. A workload counts as a whole."""
    for candidate in (annotation, *get_args(annotation)):
        if (
            isinstance(candidate, type)
            and issubclass(candidate, BaseModel)
            and candidate is not Workload
        ):
            return candidate
    return None


def _paths(model: type[BaseModel], prefix: str) -> set[str]:
    found: set[str] = set()
    for name, info in model.model_fields.items():
        path = f"{prefix}.{info.alias or name}"
        group = _is_group(info.annotation)
        found |= _paths(group, path) if group is not None else {path}
    return found


def _set_paths(value: BaseModel, prefix: str) -> set[str]:
    found: set[str] = set()
    for name, info in type(value).model_fields.items():
        item = getattr(value, name)
        path = f"{prefix}.{info.alias or name}"
        if item is None or item == []:
            continue
        if isinstance(item, BaseModel) and not isinstance(item, Workload):
            found |= _set_paths(item, path)
        else:
            found.add(path)
    return found


def _radius_fields(fault_type: str) -> set[str]:
    """The blast radius settings that mean something for a fault type."""
    names = {"labelSelector", "workloadRef"}
    if fault_type not in NODE_FAULT_TYPES | CONTROL_PLANE_FAULT_TYPES | TRAFFIC_FAULT_TYPES:
        names |= {"maxPods", "excludeLabels"}
    if fault_type in POD_FAULT_TYPES:
        names |= {"percent", "optInLabel"}
    if fault_type in _BUDGETED:
        names.add("podDisruptionBudgets")
    return {f"blastRadius.{name}" for name in names}


#: These say which fault and which engine, not how the engine should do it.
_NOT_SETTINGS = {"fault.type", "fault.engine"}


def known_fields(fault_type: str) -> set[str]:
    """Every field an engine can declare for a fault type."""
    fault = _paths(FAULT_MODELS[fault_type], "fault") - _NOT_SETTINGS
    return fault | (_paths(BlastRadius, "blastRadius") & _radius_fields(fault_type))


def asked_fields(experiment: Experiment) -> list[str]:
    """The fields this experiment relies on, sorted.

    Defaults count: whoever left ``maxPods`` out still relies on its limit of one pod.
    """
    fault, radius = experiment.fault, experiment.blast_radius
    asked = _set_paths(fault, "fault") - _NOT_SETTINGS
    asked |= _set_paths(radius, "blastRadius") & _radius_fields(fault.type)
    at_stake = takes_pods_down(fault) or fault.type in WORKLOAD_FAULT_TYPES
    if radius.pod_disruption_budgets == "ignore" or not at_stake:
        asked.discard("blastRadius.podDisruptionBudgets")
    return sorted(asked)


# --- loading --------------------------------------------------------------------------


def _entry_points() -> list[EntryPoint]:
    return list(entry_points(group=ENTRY_POINT_GROUP))


def _import(target: str) -> Any:
    module, _, attribute = target.partition(":")
    return getattr(importlib.import_module(module), attribute)


def _check_spec(name: str, spec: Any) -> EngineSpec:
    """Raises ValueError, saying what is wrong with the declaration."""
    if not isinstance(spec, EngineSpec):
        raise ValueError(f"it is a {type(spec).__name__}, not an EngineSpec")
    if spec.api_version != ENGINE_API:
        raise ValueError(
            f"it was written for engine API {spec.api_version}, and this Tremor has {ENGINE_API}"
        )
    if spec.name != name:
        raise ValueError(f"it calls itself {spec.name!r}")
    if not spec.faults:
        raise ValueError("it declares no fault types")
    for fault_type, support in spec.faults.items():
        if fault_type not in FAULT_MODELS or fault_type == "external":
            raise ValueError(f"it declares {fault_type!r}, which is not a fault Tremor injects")
        unknown = sorted(support.fields - known_fields(fault_type))
        if unknown:
            raise ValueError(f"it declares unknown fields for {fault_type}: {', '.join(unknown)}")
    if spec.name not in BUILTIN_ENGINES and not spec.undoers:
        reverting = sorted(t for t, s in spec.faults.items() if s.undo == "reverts")
        if reverting:
            raise ValueError(
                f"it reverts {', '.join(reverting)} but has no undoers for tremor recover"
            )
    return spec


class EngineRegistry:
    """The engines this copy of Tremor can use, by name."""

    def __init__(self, config: ToolConfig) -> None:
        self._load = config.engines.load
        self._entry_points: dict[str, list[EntryPoint]] = {}
        for entry in _entry_points():
            self._entry_points.setdefault(entry.name, []).append(entry)

    def names(self) -> list[str]:
        """Every engine there is, without importing any."""
        return sorted({*BUILTIN_ENGINES, *self._load, *self._entry_points})

    def source(self, name: str) -> str:
        if name in BUILTIN_ENGINES:
            return "built in"
        if name in self._load:
            return "engines.load"
        return f"package {_package(self._entry_points[name][0])}"

    def ignored(self) -> list[str]:
        """Installed engines that try to take a built-in name, in words."""
        return [
            f"{name} from package {_package(entry)} is ignored: that name is built in"
            for name in BUILTIN_ENGINES
            for entry in self._entry_points.get(name, [])
        ]

    def load(self, name: str) -> EngineSpec:
        """The declaration of ``name``, importing it. Raises :class:`EngineLoadError`."""
        if name in BUILTIN_ENGINES:
            from tremor.engines.builtin import SPECS

            return SPECS[name]
        found: list[Callable[[], Any]] = [e.load for e in self._entry_points.get(name, [])]
        if name in self._load:
            target = self._load[name]
            found.append(lambda: _import(target))
        if not found:
            raise EngineLoadError(
                f"there is no engine called {name!r} here; there is {', '.join(self.names())}"
            )
        if len(found) > 1:
            raise EngineLoadError(
                f"engine {name!r} is there more than once, among engines.load and the installed "
                "packages; remove all but one"
            )
        try:
            return _check_spec(name, found[0]())
        except (Exception, SystemExit) as exc:
            raise EngineLoadError(
                f"engine {name!r} ({self.source(name)}) cannot be used: "
                f"{str(exc) or type(exc).__name__}"
            ) from exc


def _package(entry: EntryPoint) -> str:
    return entry.dist.name if entry.dist is not None else entry.value


# --- choice ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EngineChoice:
    spec: EngineSpec
    support: FaultSupport
    #: The setting that decided it, such as ``fault.engine`` or ``--engine``.
    chosen_by: str

    @property
    def name(self) -> str:
        return self.spec.name


def _who_can(fault_type: str, config: ToolConfig) -> list[str]:
    """Built-in engines only: finding out about others would mean importing them."""
    from tremor.engines.builtin import SPECS

    allowed = config.engines.allowed
    return [
        name
        for name, spec in SPECS.items()
        if fault_type in spec.faults and (allowed is None or name in allowed)
    ]


def _lacks(spec: EngineSpec, fault_type: str, chosen_by: str, config: ToolConfig) -> str:
    name = spec.name
    text = f"the {name} engine cannot run {fault_type} (engine from {chosen_by})"
    if fault_type in spec.instead:
        text += f": {spec.instead[fault_type]}"
    others = [other for other in _who_can(fault_type, config) if other != name]
    if others:
        text += (
            f"; {' or '.join(others)} can: use --engine {others[0]}, fault.engine in the "
            "experiment, or engines.prefer in the tool config"
        )
    return text


def choose_engine(
    experiment: Experiment,
    config: ToolConfig,
    *,
    flag: str | None = None,
    in_cluster: bool = False,
    registry: EngineRegistry | None = None,
) -> EngineChoice:
    """The engine for this experiment's fault. Contacts no cluster.

    Raises :class:`EngineChoiceError` if that engine is missing, not allowed, or cannot run
    the experiment exactly as written.
    """
    from tremor.engines.builtin import SPECS

    if isinstance(experiment.fault, ExternalFault):
        raise ValueError("an external fault has no engine: another tool injects it")
    registry = registry or EngineRegistry(config)
    settings = config.engines
    fault_type = experiment.fault.type
    pin = experiment.fault.engine
    if pin is not None and flag is not None and pin != flag:
        raise EngineChoiceError(
            f"the experiment pins {pin} in fault.engine, so --engine {flag} cannot be used",
            named=True,
        )

    def load(name: str) -> EngineSpec:
        if settings.allowed is not None and name not in settings.allowed:
            raise EngineChoiceError(
                f"the {name} engine is not in engines.allowed in the tool config "
                f"({', '.join(settings.allowed)})",
                named=True,
            )
        try:
            return registry.load(name)
        except EngineLoadError as exc:
            raise EngineChoiceError(str(exc), named=True) from exc

    def use(name: str, chosen_by: str, *, named: bool = True) -> EngineChoice:
        spec = load(name)
        support = spec.faults.get(fault_type)
        if support is None:
            raise EngineChoiceError(_lacks(spec, fault_type, chosen_by, config), named=named)
        ignored = [f for f in asked_fields(experiment) if f not in support.fields]
        if ignored:
            raise EngineChoiceError(
                f"the {name} engine cannot honour {', '.join(ignored)} for {fault_type} "
                f"(engine from {chosen_by})",
                named=True,
            )
        if spec.check is not None:
            try:
                spec.check(experiment)
            except EngineError as exc:
                raise EngineChoiceError(str(exc), named=True) from exc
        return EngineChoice(spec, support, chosen_by)

    for name, chosen_by in (
        (pin, "fault.engine"),
        (flag, "--engine"),
        (settings.prefer.get(fault_type), "engines.prefer"),
    ):
        if name is not None:
            return use(name, chosen_by)
    default, chosen_by = settings.default, "engines.default"
    if in_cluster and config.runner.engine is not None:
        default, chosen_by = config.runner.engine, "runner.engine"
    if default is not None and (
        fault_type in load(default).faults or fault_type not in SPECS[NATIVE_ENGINE].faults
    ):
        return use(default, chosen_by)
    return use(NATIVE_ENGINE, "built-in default", named=False)
