"""Command line: ``tremor validate FILE`` and ``tremor run FILE``."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from tremor import (
    __version__,
    chaos_studio,
    github_runs_cli,
    kube_monkey,
    kubeprobes,
    mcp_http,
    mcp_server,
    remediation_cli,
    request_cli,
    resources_cli,
    run_resource,
    runner_loop,
    starters,
    steadybit,
    toxic_timer,
)
from tremor.approval import (
    Approval,
    ApprovalError,
    approval_path,
    file_hash,
    read_approval,
    require_approval,
    write_approval,
)
from tremor.changewindow import Refusal, refuse_now
from tremor.cluster import ClusterIdentity, ClusterIdentityError, read_cluster_uid
from tremor.console import server as console_server
from tremor.console.sources import SourceError
from tremor.drafting import CommandDrafter, DraftError
from tremor.engines.base import Engine, EngineError, UndoAction
from tremor.engines.registry import (
    EngineChoice,
    EngineChoiceError,
    EngineLoadError,
    EngineRegistry,
    EngineRequest,
    EngineSpec,
    choose_engine,
)
from tremor.findings import (
    FINDINGS_FILE,
    Finding,
    derive_findings,
    findings_document,
    load_records,
    write_findings,
)
from tremor.killswitch import (
    KILL_SWITCH_NAME,
    MAX_CHECK_SECONDS,
    ConfigMapSwitch,
    HaltFlag,
    HaltWatch,
    KillSwitch,
    KillSwitchEngaged,
    KillSwitchError,
)
from tremor.ledger import (
    DEFAULT_HEARTBEAT_SECONDS,
    DEFAULT_NAMESPACE,
    DEFAULT_STALE_SECONDS,
    LEDGER_NAMESPACE_ENV,
    EntryState,
    Ledger,
    LedgerError,
    LedgerStore,
    RecoveryReport,
    Undoer,
    default_holder,
    is_orphaned,
    orphans,
    prune,
    recover,
)
from tremor.lifecycle import LifecycleState, current_state, state_after_run
from tremor.localtime import show
from tremor.otlp import OtlpError, exporter_headers
from tremor.platforms import (
    INCIDENT_IO_TOKEN_ENV,
    KOMODOR_API_KEY_ENV,
    PAGERDUTY_ROUTING_KEY_ENV,
    PlatformRequest,
    incident_io_request,
    komodor_request,
    pagerduty_requests,
    send,
    validate_platform_url,
)
from tremor.probes import ProbeEvaluator, Prober
from tremor.readback import (
    VerificationError,
    last_outcomes,
    read_back,
    status_document,
    verify_run,
    write_status,
)
from tremor.report import run_directory, write_report
from tremor.resources import LEGACY_API_VERSION, api_version
from tremor.run_request import RequestWatch
from tremor.runner import (
    EXTERNAL_ENGINE,
    ProbeResult,
    RunObserver,
    RunResult,
    RunStatus,
    Verdict,
    handle_sigterm,
    refused_run,
    run_experiment,
)
from tremor.schema import (
    ContainerKillFault,
    ControlPlaneStopFault,
    Experiment,
    ExperimentLoadError,
    ExternalFault,
    HttpFault,
    InPodFault,
    KubernetesProbe,
    PodStressFault,
    RolloutRestartFault,
    ScaleDownFault,
    TcpFault,
    TrafficFault,
    is_control_plane_fault,
    is_external_fault,
    is_node_fault,
    load_experiment,
    uses_kubernetes_probes,
)
from tremor.signed_approval import Proof
from tremor.sink import SINK_SECRET_ENV, SinkError, build_event, deliver, validate_sink_url
from tremor.telemetry import RunTelemetry
from tremor.toolconfig import (
    CONFIG_ENV,
    AllowedCluster,
    ContextNotAllowedError,
    ControlPlaneNotAllowedError,
    ToolConfig,
    ToolConfigError,
    check_cluster_pin,
    check_context_allowed,
    check_control_plane_allowed,
    default_config_path,
    effective_allowlist,
    load_tool_config,
)
from tremor.tracker import (
    TRACKER_TOKEN_ENV,
    GitHubTracker,
    Tracker,
    TrackerError,
    Transport,
    track_findings,
)
from tremor.verdict import VerdictFeed

EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_USAGE = 2
PLAN_SCHEMA_VERSION = 1
DEFAULT_APPROVALS_DIR = "tremor-approvals"
DEFAULT_REPORT_DIR = "tremor-reports"
DEFAULT_FINDINGS_DIR = "tremor-findings"

_sleep = time.sleep
_clock = time.monotonic


def build_engine(request: EngineRequest, spec: EngineSpec) -> Engine:
    """The engine for one run. Raises :class:`EngineError` if it cannot be built."""
    return spec.start(request)


_heartbeat_seconds = DEFAULT_HEARTBEAT_SECONDS


def default_ledger_namespace(config: ToolConfig | None = None) -> str:
    """$TREMOR_LEDGER_NAMESPACE, else ``ledger.namespace`` in the tool config, else the
    runner pod's own namespace, else ``default``."""
    env = os.environ.get(LEDGER_NAMESPACE_ENV)
    if env:
        return env
    if config is not None and config.ledger.namespace:
        return config.ledger.namespace
    from tremor.kube import pod_namespace

    return pod_namespace() or DEFAULT_NAMESPACE


def _api_client(context: str | None) -> object:
    """A Kubernetes API client: the pod's service account, else the kubeconfig."""
    from tremor.kube import api_client

    return api_client(context)


def build_ledger_store(context: str | None, namespace: str) -> LedgerStore:
    """The fault ledger in the target cluster: ConfigMaps in ``namespace``."""
    from kubernetes import client

    from tremor.ledger import ConfigMapStore

    return ConfigMapStore(client.CoreV1Api(_api_client(context)), namespace)


def build_kill_switch(context: str | None, namespace: str) -> ConfigMapSwitch:
    """The kill switch in the target cluster, beside the fault ledger."""
    from kubernetes import client

    return ConfigMapSwitch(client.CoreV1Api(_api_client(context)), namespace)


def build_event_apis(context: str | None) -> tuple[object, object]:
    """The core and apps API clients that write Events on a run's targets."""
    from kubernetes import client

    api_client = _api_client(context)
    return client.CoreV1Api(api_client), client.AppsV1Api(api_client)


class _Undoers(dict[str, Undoer]):
    """The built-in undo steps, and those of other engines once a step asks for one."""

    def __init__(self, builtin: dict[str, Undoer], context: str | None) -> None:
        super().__init__(builtin)
        self._context = context

    def __missing__(self, kind: str) -> Undoer:
        engine, slash, step = kind.partition("/")
        if not slash:
            raise KeyError(kind)
        try:
            # Whatever engines.allowed says now: the fault is already there.
            factory = EngineRegistry(load_tool_config()).load(engine).undoers[step]
        except (EngineLoadError, ToolConfigError) as exc:
            raise KeyError(kind) from exc
        return lambda action: factory(self._context)(action)


def build_undoers(context: str | None) -> dict[str, Undoer]:
    """How ``tremor recover`` carries out each kind of undo step.

    Clients are built on first use, so recovering an uncordon never needs AWS or docker.
    """
    from kubernetes import client

    from tremor.engines.chaos_mesh import chaos_object_undoer
    from tremor.engines.chaosd import HttpsChaosdClient
    from tremor.engines.cloud import build_vm_adapter
    from tremor.engines.control_plane import DockerNodeShell, manifest_undoer
    from tremor.engines.istio import created_undoer, patched_undoer
    from tremor.engines.litmus import chaos_engine_undoer
    from tremor.engines.nodes import chaosd_undoer, uncordon_undoer, vm_undoer
    from tremor.engines.toxiproxy import UNDO_KIND, PodApi, toxics_undoer
    from tremor.engines.workloads import replicas_undoer, restart_undoer

    api: list[object] = []

    def api_client() -> object:
        if not api:
            api.append(_api_client(context))
        return api[0]

    def chaosd(action: UndoAction) -> tuple[str, str]:
        config = load_tool_config()
        if config.chaosd is None:
            raise EngineError(
                "recovering a chaosd attack needs the chaosd section of the tool config"
            )
        return chaosd_undoer(HttpsChaosdClient(config.chaosd))(action)

    from tremor.decoy_setup import DECOY_UNDO_KIND, delete_decoy_range_undoer

    builtin: dict[str, Undoer] = {
        DECOY_UNDO_KIND: lambda a: delete_decoy_range_undoer(
            client.AdmissionregistrationV1Api(api_client()), client.CoreV1Api(api_client())
        )(a),
        "delete-chaos-object": lambda a: chaos_object_undoer(client.CustomObjectsApi(api_client()))(
            a
        ),
        "delete-chaos-engine": lambda a: chaos_engine_undoer(
            client.CoreV1Api(api_client()), client.CustomObjectsApi(api_client())
        )(a),
        "uncordon": lambda a: uncordon_undoer(client.CoreV1Api(api_client()))(a),
        "start-vm": vm_undoer(build_vm_adapter),
        "recover-chaosd": chaosd,
        "restore-manifest": manifest_undoer(DockerNodeShell()),
        "restore-replicas": lambda a: replicas_undoer(client.AppsV1Api(api_client()))(a),
        "delete-virtual-service": lambda a: created_undoer(client.CustomObjectsApi(api_client()))(
            a
        ),
        "restore-virtual-service": lambda a: patched_undoer(client.CustomObjectsApi(api_client()))(
            a
        ),
        UNDO_KIND: lambda a: toxics_undoer(client.BatchV1Api(api_client()), PodApi(api_client()))(
            a
        ),
        "undo-restart": lambda a: restart_undoer(client.AppsV1Api(api_client()))(a),
    }
    return _Undoers(builtin, context)


def current_context() -> str | None:
    """The context a run without --context uses: ``in-cluster`` in a pod, else the
    kubeconfig's current context, or None if it cannot be read."""
    from tremor.kube import resolve_context

    return resolve_context(None)


def _pin_preflight(args: argparse.Namespace, config: ToolConfig, cluster: ClusterIdentity) -> bool:
    """False, saying why, if this run's context is pinned to a cluster it does not reach."""
    if not any(isinstance(entry, AllowedCluster) for entry in config.allowed_contexts):
        return True
    try:
        check_cluster_pin(args.context or current_context(), config.allowed_contexts, cluster.uid)
    except ContextNotAllowedError as exc:
        print(f"refused: {exc}; nothing was run", file=sys.stderr)
        return False
    return True


def _cluster_uid_or_none(cluster: ClusterIdentity) -> str | None:
    """The UID for the run record. A run that no pin covers goes ahead without it."""
    try:
        return cluster.uid()
    except ClusterIdentityError as exc:
        print(f"cluster UID not recorded: {exc}", file=sys.stderr)
        return None


def _node_preflight(
    args: argparse.Namespace, cluster: ClusterIdentity, exp: Experiment | None = None
) -> tuple[ToolConfig, str] | None:
    """Check the shared allowlist for a node or control-plane fault.

    Control-plane faults must also be switched on in the tool config and fit its
    duration cap. Print why and return None on refusal.
    """
    try:
        config = load_tool_config()
    except ToolConfigError as exc:
        print(f"tool config: {exc}", file=sys.stderr)
        return None
    if exp is not None:
        try:
            check_control_plane_allowed(exp, config)
        except ControlPlaneNotAllowedError as exc:
            print(f"refused: {exc}; nothing was run", file=sys.stderr)
            return None
    context = args.context or current_context()
    try:
        check_context_allowed(context, config, cluster.uid)
    except ContextNotAllowedError as exc:
        print(f"refused: {exc}; nothing was run", file=sys.stderr)
        return None
    if context is None:  # check_context_allowed refuses None
        return None
    return config, context


def build_prober(exp: Experiment, context: str | None) -> ProbeEvaluator:
    """A prober for one run. It reaches the cluster only for a kubernetes probe."""
    return Prober(
        kubernetes=kubeprobes.KubernetesReader(
            exp.blast_radius, connect=lambda: kubeprobes.connect(context)
        )
    )


def _observed_cluster(args: argparse.Namespace, exp: Experiment) -> tuple[str | None, str | None]:
    """The context and cluster UID to record for a run that only watches.

    Both None unless a kubernetes probe makes Tremor contact a cluster at all.
    """
    if not uses_kubernetes_probes(exp):
        return None, None
    context = args.context or current_context()
    return context, _cluster_uid_or_none(ClusterIdentity(context, read_cluster_uid))


def _succeeded(result: RunResult, expect: str) -> bool:
    if result.dry_run:
        # A dry run changes nothing, so it can only be inconclusive. Success means
        # steady state held and targets were selected.
        return result.status is RunStatus.COMPLETED
    if expect == "aborted":
        # A gate for "this fault must trip the abort and the cluster must recover".
        # A run a person stopped is inconclusive: no abort condition was tested.
        return (
            result.status is RunStatus.ABORTED
            and result.verdict is Verdict.REFUTED
            and result.restore is not None
            and result.restore.ok
        )
    return result.verdict is Verdict.HELD


def _load(path: str) -> Experiment | None:
    try:
        return load_experiment(path)
    except (ExperimentLoadError, ValidationError) as exc:
        print(f"{path}: invalid experiment\n{exc}", file=sys.stderr)
        return None


def pick_engine(
    exp: Experiment, config: ToolConfig, flag: str | None = None, *, in_cluster: bool = False
) -> EngineChoice | None:
    """The engine for a run, or None if another tool injects the fault.

    Raises :class:`EngineChoiceError` if the run must not start.
    """
    if is_external_fault(exp):
        return None
    return choose_engine(exp, config, flag=flag, in_cluster=in_cluster)


def _cmd_validate(args: argparse.Namespace) -> int:
    exp = _load(args.file)
    if exp is None:
        return EXIT_USAGE
    config = _tool_config_or_none()
    if config is None:
        return EXIT_USAGE
    try:
        pick_engine(exp, config, args.engine)
    except EngineChoiceError as exc:
        if exc.named:
            print(f"{args.file}: {exc}", file=sys.stderr)
            return EXIT_USAGE
        print(f"{args.file}: note: {exc}", file=sys.stderr)
    print(f"{args.file}: ok ({exp.metadata.name}, fault {exp.fault.type})")
    if exp.api_version == LEGACY_API_VERSION and not _is_resource_file(args.file):
        print(resources_cli.legacy_hint(args.file), file=sys.stderr)
    return EXIT_OK


def _is_resource_file(path: str) -> bool:
    import yaml

    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return False
    return isinstance(data, dict) and data.get("apiVersion") == api_version()


def _target_text(exp: Experiment) -> str:
    br = exp.blast_radius
    if isinstance(exp.fault, ExternalFault):
        return (
            f"watch only, while {exp.fault.tool} injects: {exp.fault.description} (aimed at pods "
            f"{br.pods_text()} in namespace {br.namespace!r})"
        )
    if isinstance(exp.fault, ControlPlaneStopFault):
        return (
            f"{exp.fault.type} of {exp.fault.component} on "
            f"{exp.fault.node or 'the kind control-plane node'}, watching pods "
            f"{br.pods_text()} in namespace {br.namespace!r}"
        )
    if isinstance(exp.fault, ScaleDownFault | RolloutRestartFault):
        to = f" to {exp.fault.replicas} replicas" if isinstance(exp.fault, ScaleDownFault) else ""
        return (
            f"{exp.fault.type} of {exp.fault.workload.ref}{to}, {br.text()} "
            f"in namespace {br.namespace!r}"
        )
    if isinstance(exp.fault, TrafficFault):
        return (
            f"{exp.fault.type} ({exp.fault.summary()}), watching pods "
            f"{br.pods_text()} in namespace {br.namespace!r}"
        )
    if exp.nodes is not None:
        return (
            f"{exp.fault.type} on node(s) {', '.join(exp.nodes.names)}, watching pods "
            f"{br.pods_text()} in namespace {br.namespace!r}"
        )
    effect = f" ({exp.fault.summary()})" if isinstance(exp.fault, InPodFault) else ""
    return f"{exp.fault.type}{effect} on {br.text()} in namespace {br.namespace!r}"


def _confirm(
    exp: Experiment, context: str | None, engine_name: str, cluster_uid: str | None
) -> bool:
    print(
        f"About to run {exp.metadata.name!r}: {_target_text(exp)}, "
        f"context {context or '(current)'}, cluster {cluster_uid or 'unknown'}, "
        f"engine {engine_name}.\n"
        "Only run this against a cluster you own."
    )
    return input("Proceed? [y/N] ").strip().lower() in {"y", "yes"}


def _sink_label(args: argparse.Namespace, flag: str) -> str:
    """The flag, or the tool config key it came from, for messages."""
    origin: dict[str, str] = getattr(args, "sink_origin", {})
    return origin.get(flag, flag)


def _apply_config_sinks(args: argparse.Namespace, config: ToolConfig) -> None:
    """Fill each sink option the command line left unset from the tool config's sinks."""
    sinks = config.sinks
    origin: dict[str, str] = {}
    if args.sink is None and sinks.webhook is not None:
        args.sink = sinks.webhook.url
        args.sink_format = sinks.webhook.format
        origin["--sink"] = "sinks.webhook in the tool config"
    if args.incident_io is None and sinks.incident_io is not None:
        args.incident_io = sinks.incident_io.url
        args.incident_io_page = args.incident_io_page or sinks.incident_io.page
        origin["--incident-io"] = "sinks.incidentIo in the tool config"
    if not args.pagerduty and sinks.pagerduty is not None:
        args.pagerduty = True
        args.pagerduty_trigger = args.pagerduty_trigger or sinks.pagerduty.trigger
        origin["--pagerduty"] = "sinks.pagerduty in the tool config"
    if args.komodor is None and sinks.komodor is not None:
        args.komodor = sinks.komodor.url
        origin["--komodor"] = "sinks.komodor in the tool config"
    args.sink_origin = origin


def _check_platforms(args: argparse.Namespace) -> str | None:
    """Return why the platform sink options cannot be used, or None if they can."""
    if args.incident_io_page and not args.incident_io:
        return "--incident-io-page needs --incident-io"
    if args.pagerduty_trigger and not args.pagerduty:
        return "--pagerduty-trigger needs --pagerduty"
    wanted = [
        ("--incident-io", args.incident_io, INCIDENT_IO_TOKEN_ENV),
        ("--pagerduty", args.pagerduty, PAGERDUTY_ROUTING_KEY_ENV),
        ("--komodor", args.komodor, KOMODOR_API_KEY_ENV),
    ]
    for flag, value, env in wanted:
        if not value:
            continue
        label = _sink_label(args, flag)
        if isinstance(value, str):
            try:
                validate_platform_url(value)
            except SinkError as exc:
                return f"{label}: {exc}"
        if not os.environ.get(env):
            return f"{label} needs {env} to be set"
    return None


def _send_to_platforms(args: argparse.Namespace, result: RunResult, json_path: Path) -> None:
    if not (args.incident_io or args.pagerduty or args.komodor):
        return
    if result.dry_run:
        print("platform sinks: dry run, nothing sent", file=sys.stderr)
        return
    requests: list[PlatformRequest] = []
    if args.incident_io:
        request = incident_io_request(
            result,
            args.incident_io,
            os.environ[INCIDENT_IO_TOKEN_ENV],
            page=args.incident_io_page,
        )
        if request is not None:
            requests.append(request)
    if args.pagerduty:
        requests.extend(
            pagerduty_requests(
                result, os.environ[PAGERDUTY_ROUTING_KEY_ENV], trigger=args.pagerduty_trigger
            )
        )
    if args.komodor:
        requests.append(komodor_request(result, args.komodor, os.environ[KOMODOR_API_KEY_ENV]))
    for request in requests:
        delivery = send(request)
        result.platform_sinks.append(delivery)
        if not delivery.delivered:
            print(
                f"{request.platform} {request.kind}: not delivered after "
                f"{delivery.attempts} attempt(s)",
                file=sys.stderr,
            )
    json_path.write_text(result.model_dump_json(indent=2, by_alias=True) + "\n", encoding="utf-8")


def _ledger_preflight(
    context: str | None, namespace: str | None, config: ToolConfig
) -> Ledger | None:
    """Open the fault ledger and refuse to run while an orphaned fault is still open."""
    namespace = namespace or default_ledger_namespace(config)
    try:
        store = build_ledger_store(context, namespace)
        left = orphans(store)
    except (LedgerError, EngineError) as exc:
        print(
            f"refused: cannot read the fault ledger in namespace {namespace!r}: {exc}; "
            "nothing was run",
            file=sys.stderr,
        )
        return None
    if left:
        print(
            "refused: the fault ledger has faults from earlier runs that were never undone; "
            "nothing was run",
            file=sys.stderr,
        )
        for stored in left:
            entry = stored.entry
            print(
                f"  {entry.run_id}: {entry.experiment} ({entry.fault_type}), opened "
                f"{entry.opened_at.isoformat()} by {entry.holder}",
                file=sys.stderr,
            )
        print(f"run: tremor recover --ledger-namespace {namespace}", file=sys.stderr)
        return None
    return Ledger(store, heartbeat_seconds=_heartbeat_seconds)


def _switch_preflight(
    context: str | None, namespace: str | None, config: ToolConfig
) -> KillSwitch | None:
    """The kill switch for this run, or None, saying why, if it is on or unreadable."""
    namespace = namespace or default_ledger_namespace(config)
    try:
        switch = build_kill_switch(context, namespace)
        flag = switch.read()
    except (KillSwitchError, EngineError) as exc:
        print(f"refused: {exc}; nothing was run", file=sys.stderr)
        return None
    if flag is not None:
        print(
            f"refused: the kill switch is on ({switch.location}): {flag.describe()}; "
            "nothing was run. To allow runs again: tremor resume "
            f"--ledger-namespace {namespace}",
            file=sys.stderr,
        )
        return None
    return switch


def _ledger_namespace_or_default(args: argparse.Namespace) -> str:
    """The ledger's namespace for a command that must work even with a broken config."""
    config: ToolConfig | None = None
    if not args.ledger_namespace:
        try:
            config = load_tool_config()
        except ToolConfigError as exc:
            print(
                f"tool config: {exc}; using the default ledger namespace rules",
                file=sys.stderr,
            )
    return args.ledger_namespace or default_ledger_namespace(config)


def _print_runs_stopped(context: str | None, namespace: str) -> None:
    """Say which runs the switch reaches: in the wrong namespace it would stop none."""
    now = datetime.now(timezone.utc)
    try:
        stored = build_ledger_store(context, namespace).list()
    except (LedgerError, EngineError) as exc:
        print(f"cannot list the runs in progress: {exc}", file=sys.stderr)
        return
    live = [
        s.entry for s in stored if not is_orphaned(s, now=now, stale_seconds=DEFAULT_STALE_SECONDS)
    ]
    live = [e for e in live if e.state is EntryState.OPEN]
    for entry in live:
        print(f"  stopping {entry.run_id}: {entry.experiment} ({entry.fault_type})")
    if not live:
        print(
            f"no run in progress is recorded in namespace {namespace!r}. The switch covers only "
            "runs whose fault ledger is there; use --ledger-namespace for another",
            file=sys.stderr,
        )


def _cmd_halt(args: argparse.Namespace) -> int:
    namespace = _ledger_namespace_or_default(args)
    try:
        switch = build_kill_switch(args.context, namespace)
        if args.status:
            return _print_switch(switch, as_json=args.json)
        already = switch.engage(
            HaltFlag(
                reason=args.reason,
                by=args.by or os.environ.get("TREMOR_STARTED_BY") or None,
                at=datetime.now(timezone.utc).replace(microsecond=0),
            )
        )
    except (KillSwitchError, EngineError) as exc:
        state = "cannot tell whether the kill switch is on" if args.status else "kill switch NOT on"
        print(f"{state}: {exc}", file=sys.stderr)
        if not args.status:
            print(
                f"try: kubectl -n {namespace} create configmap {KILL_SWITCH_NAME}", file=sys.stderr
            )
        return EXIT_RUN_FAILED
    if args.json:
        return _print_switch(switch, as_json=True)
    if already is not None:
        print(f"kill switch was already on ({switch.location}): {already.describe()}")
    else:
        print(
            f"kill switch is on ({switch.location}). Runs there halt and restore within one "
            "probe interval, and no new run starts until: "
            f"tremor resume --ledger-namespace {namespace}"
        )
    _print_runs_stopped(args.context, namespace)
    return EXIT_OK


def _print_switch(switch: KillSwitch, *, as_json: bool) -> int:
    flag = switch.read()
    if as_json:
        body = {
            "halted": flag is not None,
            "location": switch.location,
            "reason": flag.reason if flag else None,
            "by": flag.by if flag else None,
            "at": flag.at.isoformat() if flag and flag.at else None,
        }
        print(json.dumps(body))
    elif flag is None:
        print(f"kill switch is off ({switch.location})")
    else:
        print(f"kill switch is on ({switch.location}): {flag.describe()}")
    return EXIT_OK


def _cmd_resume(args: argparse.Namespace) -> int:
    namespace = _ledger_namespace_or_default(args)
    try:
        switch = build_kill_switch(args.context, namespace)
        cleared = switch.clear()
    except (KillSwitchError, EngineError) as exc:
        print(f"kill switch not cleared: {exc}", file=sys.stderr)
        return EXIT_RUN_FAILED
    if cleared:
        print(f"kill switch is off ({switch.location}). Approved runs that waited start now")
    else:
        print(f"kill switch was already off ({switch.location})")
    return EXIT_OK


def _print_report(report: RecoveryReport) -> None:
    words = {
        "recovered": "recovered",
        "incomplete": "NOT fully recovered",
        "would-recover": "would recover",
        "skipped-live": "skipped, still running",
        "skipped-conflict": "skipped, another process is acting on it",
    }
    print(f"{report.run_id}: {report.experiment} ({report.fault_type}): {words[report.decision]}")
    if report.detail:
        print(f"  {report.detail}")
    if report.decision in {"recovered", "incomplete"} and not report.outcomes:
        print("  nothing to undo; deleted pods are replaced by their controllers")
    for outcome in report.outcomes:
        print(f"  {outcome.result:<15} {outcome.label}: {outcome.detail}")
        if outcome.result == "failed":
            print(f"  {'':<15} by hand: {outcome.manual}")


def _cmd_recover(args: argparse.Namespace) -> int:
    if args.force and not args.run_id:
        print("--force needs --run-id, so a live run is never undone by accident", file=sys.stderr)
        return EXIT_USAGE
    namespace = _ledger_namespace_or_default(args)
    context = args.context
    try:
        store = build_ledger_store(context, namespace)
        if args.prune:
            gone = prune(store)
            print(f"pruned {len(gone)} recovered entr{'y' if len(gone) == 1 else 'ies'}")
            return EXIT_OK
        if args.list:
            now = datetime.now(timezone.utc)
            entries = store.list()
            if args.json:
                print(
                    json.dumps(
                        [
                            {
                                **s.entry.model_dump(mode="json", by_alias=True),
                                "heartbeatAt": s.heartbeat_at.isoformat(),
                                "orphaned": is_orphaned(
                                    s, now=now, stale_seconds=args.stale_seconds
                                ),
                            }
                            for s in entries
                        ],
                        indent=2,
                    )
                )
                return EXIT_OK
            if not entries:
                print(f"no entries in the fault ledger ({store.location})")
            for s in entries:
                state = s.entry.state.value
                if is_orphaned(s, now=now, stale_seconds=args.stale_seconds):
                    state = "orphaned"
                print(
                    f"{s.entry.run_id}  {state:<10} {s.entry.experiment} ({s.entry.fault_type}) "
                    f"opened {s.entry.opened_at.isoformat()} by {s.entry.holder}, "
                    f"{len(s.entry.actions)} undo step(s)"
                )
            return EXIT_OK
        reports = recover(
            store,
            build_undoers(context),
            by=args.by or os.environ.get("TREMOR_STARTED_BY") or default_holder(),
            stale_seconds=args.stale_seconds,
            run_id=args.run_id,
            force=args.force,
            dry_run=args.dry_run,
        )
    except (LedgerError, EngineError) as exc:
        print(f"cannot read the fault ledger in namespace {namespace!r}: {exc}", file=sys.stderr)
        return EXIT_RUN_FAILED
    failed = any(r.decision in {"incomplete", "skipped-conflict"} for r in reports)
    if args.json:
        print(
            json.dumps(
                {"ledger": store.location, "results": [r.to_json() for r in reports]}, indent=2
            )
        )
        return EXIT_RUN_FAILED if failed else EXIT_OK
    if not reports:
        print(f"no open faults in the fault ledger ({store.location})")
    for report in reports:
        _print_report(report)
    return EXIT_RUN_FAILED if failed else EXIT_OK


def sink_problem(args: argparse.Namespace, tool_config: ToolConfig) -> str | None:
    """Fill sink options from the tool config. Return why the run must not start, if so."""
    if not args.no_config_sinks:
        _apply_config_sinks(args, tool_config)
    if args.sink:
        try:
            validate_sink_url(args.sink)
        except SinkError as exc:
            return f"sink: {exc}"
        if not os.environ.get(SINK_SECRET_ENV):
            return f"{_sink_label(args, '--sink')} needs {SINK_SECRET_ENV} to be set"
    return _check_platforms(args)


class _Halted(BaseException):
    """The kill switch stopped an attack step.

    A BaseException so that a step's own error handling cannot record it as a failed
    request and carry on. Cleanup in ``finally`` blocks still runs.
    """


def _unless_halted(watch: HaltWatch, call: Callable[..., Any]) -> Callable[..., Any]:
    """``call``, made only while the kill switch is off. Deletes always go through."""

    def guarded(*args: Any) -> Any:
        if not args or args[0] != "DELETE":
            try:
                watch.check()
            except KillSwitchEngaged as exc:
                raise _Halted(str(exc)) from exc
        return call(*args)

    return guarded


def _run_attack_step(exp: Experiment, args: argparse.Namespace) -> int:
    """Build a decoy range, run one built-in attack step inside it, then take the range away.

    The same approval checks as every other fault apply: the approval record must match the
    file's bytes, and its approver must be on the list in the tool config. The range is
    created from the setup plan, and its undo step is written to the fault ledger before
    anything is created, so it is removed even if the run is killed. The decoy's token lasts
    ten minutes and is held in memory only.

    Change windows, cluster pins and the kill switch apply as they do to other runs. A dry run
    is held to all three as well, then stops before anything is created or sent. The switch is
    read again before each request, so turning it on stops the step and removes the range.

    The probe targets, the control namespace and the
    probe image come from the environment, not the experiment: TREMOR_ATTACK_PROBES
    (name=host:port, comma separated), TREMOR_ATTACK_CONTROL_NAMESPACE and TREMOR_PROBE_IMAGE
    (needs python3). The web, AI and network steps also need
    TREMOR_DECOY_WEB_IMAGE, an image with Python and Tremor installed, for the decoy site, the
    mock AI app or the decoy listener.
    """
    import os
    import uuid

    from kubernetes import client as k8s
    from kubernetes import utils
    from kubernetes.client import ApiClient
    from kubernetes.client.exceptions import ApiException

    from tremor.ai_probes import AI_STEPS
    from tremor.apigroup import api_group
    from tremor.attack_executor import (
        FAKE_SHELL_STEP,
        FAKE_WRITE_STEP,
        TARGET_STEPS,
        Send,
        break_in_step_objects,
        decoy_configuration,
        live_anonymous_send,
        live_exec,
        live_runner_send,
        live_send,
        shell_step_objects,
    )
    from tremor.attack_guard import PROTECTED_NAMESPACES, GuardError
    from tremor.attack_probe_pod import pod_probes
    from tremor.attack_run import parse_probe_targets, run_attack_experiment
    from tremor.attack_setup import WORKLOAD_SA, namespace_object, setup_plan
    from tremor.decoy_ai import ai_target_plan
    from tremor.decoy_net import net_target_plan
    from tremor.decoy_setup import (
        apply_setup,
        decoy_undo_action,
        delete_decoy_range_undoer,
        mint_decoy_token,
        mint_token,
    )
    from tremor.decoy_web import web_target_plan
    from tremor.engines.base import EngineError
    from tremor.kube import api_client
    from tremor.ledger import RESOLVED
    from tremor.net_probes import NET_STEPS
    from tremor.schema import AttackStepFault
    from tremor.web_probes import FIREWALL_STEPS

    if not args.approved:
        print("refused: an attack-step run needs --approved; nothing was run", file=sys.stderr)
        return EXIT_USAGE
    if not isinstance(exp.fault, AttackStepFault):
        print("refused: not an attack-step experiment", file=sys.stderr)
        return EXIT_USAGE
    tool_config = _tool_config_or_none()
    if tool_config is None:
        return EXIT_USAGE
    try:
        approved_by = require_approval(args.file, args.approvals_dir).approved_by
    except ApprovalError as exc:
        print(f"not approved: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if not tool_config.approvals.allows(approved_by):
        print(
            f"not approved: {approved_by!r} is not in approvals.approvers in the tool "
            f"config ({default_config_path()}); someone on that list must approve it",
            file=sys.stderr,
        )
        return EXIT_USAGE
    namespace = exp.blast_radius.namespace
    if namespace in PROTECTED_NAMESPACES:
        print(f"refused: {namespace} is a protected namespace; nothing was run", file=sys.stderr)
        return EXIT_USAGE
    control_namespace = os.environ.get("TREMOR_ATTACK_CONTROL_NAMESPACE", "")
    probe_image = os.environ.get("TREMOR_PROBE_IMAGE", "")
    web_image = os.environ.get("TREMOR_DECOY_WEB_IMAGE", "")
    firewall_image = os.environ.get("TREMOR_DECOY_FIREWALL_IMAGE", "")
    if exp.fault.step in TARGET_STEPS and not web_image:
        print(
            "refused: TREMOR_DECOY_WEB_IMAGE must name an image with Python and Tremor; "
            "nothing was run",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if exp.fault.step in FIREWALL_STEPS and not firewall_image:
        print(
            "refused: TREMOR_DECOY_FIREWALL_IMAGE must name an image with lewaf installed; "
            "nothing was run",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if not control_namespace or control_namespace == namespace:
        print(
            "refused: TREMOR_ATTACK_CONTROL_NAMESPACE must name a namespace other than the "
            "decoy namespace, with no deny-all policy; nothing was run",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if not probe_image:
        print(
            "refused: TREMOR_PROBE_IMAGE must name an image with python3; nothing was run",
            file=sys.stderr,
        )
        return EXIT_USAGE
    try:
        targets = parse_probe_targets(os.environ.get("TREMOR_ATTACK_PROBES", ""))
    except ValueError as exc:
        print(f"refused: {exc}; nothing was run", file=sys.stderr)
        return EXIT_USAGE
    if not targets:
        print(
            "refused: no probe targets were given, so isolation is not shown; nothing was run",
            file=sys.stderr,
        )
        return EXIT_USAGE
    refusal = refuse_now(tool_config.change_windows, exp)
    if refusal is not None:
        if args.dry_run:
            print(f"refused: {refusal.message}; nothing was run", file=sys.stderr)
        else:
            _record_refusal(
                args,
                exp,
                refusal,
                None,
                engine="attack-step",
                file_hash_value=file_hash(args.file),
                approved_by=approved_by,
                approval_signatures=(),
                lifecycle=lifecycle_of(args.file, exp, args.approvals_dir, args.report_dir),
            )
        return EXIT_USAGE
    context = getattr(args, "context", None)
    if not _pin_preflight(args, tool_config, ClusterIdentity(context, read_cluster_uid)):
        return EXIT_USAGE
    try:
        client = api_client(context)
    except EngineError as exc:
        print(f"refused: {exc}; nothing was run", file=sys.stderr)
        return EXIT_USAGE
    core = k8s.CoreV1Api(client)
    try:
        core.read_namespace(namespace)
    except ApiException as exc:
        if exc.status != 404:
            print(f"refused: cannot read namespace {namespace}: {exc.reason}", file=sys.stderr)
            return EXIT_USAGE
    else:
        print(
            f"refused: namespace {namespace} already exists; a decoy range is created fresh and "
            "never reused, so nothing was run",
            file=sys.stderr,
        )
        return EXIT_USAGE
    kill_switch = _switch_preflight(context, args.ledger_namespace, tool_config)
    if kill_switch is None:
        return EXIT_USAGE
    if args.dry_run:
        print(
            f"dry run: {exp.fault.step} would run in a new decoy namespace {namespace}; "
            "nothing was created or sent"
        )
        return EXIT_OK
    ledger = _ledger_preflight(context, args.ledger_namespace, tool_config)
    if ledger is None:
        return EXIT_USAGE
    watch = HaltWatch(kill_switch, interval_seconds=MAX_CHECK_SECONDS, sleep=_sleep, clock=_clock)
    group = api_group()
    fault = ledger.open(
        run_id=uuid.uuid4().hex[:12], experiment=exp, engine="attack-step", context=context
    )
    undo_action = decoy_undo_action(namespace)
    undo = delete_decoy_range_undoer(k8s.AdmissionregistrationV1Api(client), core)
    # Recorded before the first change, so a run killed midway can still be recovered.
    fault.record(undo_action)
    stem = Path(args.file).stem
    report_dir = Path(args.report_dir)
    code = EXIT_OK
    try:
        if exp.fault.step == "shell-in-pod":
            extra = shell_step_objects(namespace)
        elif exp.fault.step in (FAKE_SHELL_STEP, FAKE_WRITE_STEP):
            extra = break_in_step_objects(namespace)
        else:
            extra = []
        if exp.fault.step in TARGET_STEPS:
            if exp.fault.step in NET_STEPS:
                plan = net_target_plan
            else:
                plan = ai_target_plan if exp.fault.step in AI_STEPS else web_target_plan
            extra = [*extra, *plan(namespace, api_group=group, image=web_image)]
        create = _unless_halted(watch, lambda obj: utils.create_from_dict(client, obj))  # type: ignore[no-untyped-call]
        apply_setup(setup_plan(namespace, api_group=group, extra=extra), create)
        labels = dict(namespace_object(namespace, api_group=group)["metadata"]["labels"])
        token = mint_decoy_token(core, namespace)
        host = client.configuration.host
        decoy = ApiClient(
            decoy_configuration(host, ca_file=client.configuration.ssl_ca_cert),
            header_name="Authorization",
            header_value=f"Bearer {token}",
        )

        def mint_stolen_token(pod_name: str, pod_uid: str) -> Send:
            # Minted only for the stolen-token-replay step, bound to its throwaway pod
            # (boundObjectRef), never read off a running pod and held in memory only,
            # like the decoy's own token above.
            workload_token = mint_token(
                core,
                namespace,
                WORKLOAD_SA,
                bound_pod_name=pod_name,
                bound_pod_uid=pod_uid,
            )
            workload = ApiClient(
                decoy_configuration(host, ca_file=client.configuration.ssl_ca_cert),
                header_name="Authorization",
                header_value=f"Bearer {workload_token}",
            )
            return live_send(workload.rest_client, host, workload_token)

        probe = pod_probes(core, namespace, control_namespace, image=probe_image, targets=targets)
        path = run_attack_experiment(
            exp.fault.step,
            namespace,
            send=_unless_halted(watch, live_send(decoy.rest_client, host, token)),
            api_group=group,
            labels=labels,
            experiment=stem,
            report_dir=report_dir,
            network_log=report_dir / f"network-{stem}.jsonl",
            probe=_unless_halted(watch, probe),
            exec_send=_unless_halted(watch, live_exec(decoy)),
            runner_send=_unless_halted(watch, live_runner_send(client)),
            anonymous_send=_unless_halted(watch, live_anonymous_send(decoy.rest_client, host)),
            mint_stolen_token=_unless_halted(watch, mint_stolen_token),
            attacker_image=probe_image,
            firewall_image=firewall_image or None,
        )
        print(f"attack report written: {path}")
    except _Halted as exc:
        print(f"attack step stopped: {exc}", file=sys.stderr)
        code = EXIT_RUN_FAILED
    except GuardError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        code = EXIT_USAGE
    except (ApiException, EngineError, OSError) as exc:
        print(f"attack step failed: {exc}", file=sys.stderr)
        code = EXIT_RUN_FAILED
    finally:
        result, detail = undo(undo_action)
        print(f"decoy range: {detail}", file=sys.stderr)
        if result in RESOLVED:
            fault.close()
        else:
            fault.leave_open(detail)
            print(f"run: tremor recover --ledger-namespace {fault.location}", file=sys.stderr)
            code = EXIT_RUN_FAILED
    return code


def _cmd_run(args: argparse.Namespace) -> int:
    exp = _load(args.file)
    if exp is None:
        return EXIT_USAGE
    if isinstance(exp.fault, ExternalFault):
        print(
            f"refused: {exp.fault.tool} injects this fault, not Tremor, so there is nothing to "
            f"run. Watch it with: tremor observe {args.file}",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if exp.fault.type == "attack-step":
        return _run_attack_step(exp, args)
    tool_config = _tool_config_or_none()
    if tool_config is None:
        return EXIT_USAGE
    problem = sink_problem(args, tool_config)
    if problem is not None:
        print(f"{problem}; nothing was run", file=sys.stderr)
        return EXIT_USAGE
    approved_by: str | None = None
    if args.approved:
        try:
            approved_by = require_approval(args.file, args.approvals_dir).approved_by
        except ApprovalError as exc:
            print(f"not approved: {exc}", file=sys.stderr)
            return EXIT_USAGE
        if not tool_config.approvals.allows(approved_by):
            print(
                f"not approved: {approved_by!r} is not in approvals.approvers in the tool "
                f"config ({default_config_path()}); someone on that list must approve it",
                file=sys.stderr,
            )
            return EXIT_USAGE
    try:
        choice = pick_engine(exp, tool_config, args.engine)
    except EngineChoiceError as exc:
        print(f"refused: {exc}; nothing was run", file=sys.stderr)
        return EXIT_USAGE
    lifecycle_before = lifecycle_of(args.file, exp, args.approvals_dir, args.report_dir)
    code, _ = execute_run(
        args,
        exp,
        choice,
        tool_config=tool_config,
        file_hash_value=file_hash(args.file),
        approved_by=approved_by,
        lifecycle_before=lifecycle_before,
    )
    return code


def _started_by(args: argparse.Namespace) -> str | None:
    return args.started_by or os.environ.get("TREMOR_STARTED_BY") or None


def _record_refusal(
    args: argparse.Namespace,
    exp: Experiment,
    refusal: Refusal,
    choice: EngineChoice | None,
    *,
    engine: str | None = None,
    file_hash_value: str,
    approved_by: str | None,
    approval_signatures: Sequence[Proof],
    lifecycle: LifecycleState,
) -> dict[str, object]:
    """Write the report of a run the change windows refused, and say so.

    Nothing is sent to sinks: no run took place.
    """
    result = refused_run(
        exp,
        refusal.message,
        engine=engine or (choice.name if choice is not None else EXTERNAL_ENGINE),
        context=args.context,
        expect=args.expect,
        started_by=_started_by(args),
        file_hash=file_hash_value,
        approved_by=approved_by,
        approval_signatures=approval_signatures,
    )
    result.lifecycle_state = lifecycle
    result.engine_chosen_by = choice.chosen_by if choice is not None else None
    json_path, md_path = write_report(result, args.report_dir)
    summary: dict[str, object] = {
        "experiment": exp.metadata.name,
        "status": result.status.value,
        "verdict": result.verdict.value,
        "restoreOk": None,
        "lifecycleState": lifecycle.value,
        "runId": result.run_id,
        "ledgerState": None,
        "abortReason": None,
        "error": result.error,
        "refusal": refusal.to_status(),
        "reportJson": str(json_path),
        "reportMd": str(md_path),
        "exitCode": EXIT_USAGE,
    }
    if args.json:
        print(json.dumps(summary))
    print(f"refused: {refusal.message}; nothing was run\n  report: {md_path}", file=sys.stderr)
    return summary


def execute_run(
    args: argparse.Namespace,
    exp: Experiment,
    choice: EngineChoice | None,
    *,
    tool_config: ToolConfig,
    file_hash_value: str,
    approved_by: str | None,
    approval_signatures: Sequence[Proof] = (),
    lifecycle_before: LifecycleState,
    on_outcome: Callable[[dict[str, object]], None] | None = None,
    verdict_feed: VerdictFeed | None = None,
    request: RequestWatch | None = None,
) -> tuple[int, dict[str, object] | None]:
    """Run an experiment already loaded and approved; return the exit code and summary.

    ``choice`` comes from :func:`pick_engine`. An external fault has none and is only watched:
    no engine and no fault ledger, but the same change windows, cluster pin
    and kill switch as any other run.

    The summary is None when the run was refused before it started, except by a change
    window: that refusal is written to a report, and its summary has status ``refused``.

    ``on_outcome`` gets the summary of a finished run before anything is sent to sinks,
    so a caller can record it first.

    ``verdict_feed`` is started once nothing more can refuse the run, and closed after it.

    ``request`` is the run request behind this run. The run stops when it is over.
    """
    refusal = None if args.dry_run else refuse_now(tool_config.change_windows, exp)
    if refusal is not None:
        return EXIT_USAGE, _record_refusal(
            args,
            exp,
            refusal,
            choice,
            file_hash_value=file_hash_value,
            approved_by=approved_by,
            approval_signatures=approval_signatures,
            lifecycle=lifecycle_before,
        )
    secret = os.environ.get(SINK_SECRET_ENV)
    otlp = tool_config.telemetry.otlp
    try:
        otlp_headers = exporter_headers(otlp.endpoint) if otlp is not None else {}
    except OtlpError as exc:
        print(f"telemetry: {exc}; nothing was run", file=sys.stderr)
        return EXIT_USAGE, None
    context: str | None = args.context
    node_config: ToolConfig | None = None
    control_plane = is_control_plane_fault(exp)
    watches = choice is None
    cluster = ClusterIdentity(context, read_cluster_uid)
    if not _pin_preflight(args, tool_config, cluster):
        return EXIT_USAGE, None
    if is_node_fault(exp) or control_plane:
        preflight = _node_preflight(args, cluster, exp if control_plane else None)
        if preflight is None:
            return EXIT_USAGE, None
        node_config, context = preflight
    ledger: Ledger | None = None
    kill_switch: KillSwitch | None = None
    if not args.dry_run:
        kill_switch = _switch_preflight(context, args.ledger_namespace, tool_config)
        if kill_switch is None:
            return EXIT_USAGE, None
        if not watches:
            ledger = _ledger_preflight(context, args.ledger_namespace, tool_config)
            if ledger is None:
                return EXIT_USAGE, None
    cluster_uid = _cluster_uid_or_none(cluster)
    if not args.yes and not args.dry_run:
        if not sys.stdin.isatty():
            print("refusing to run without a terminal; pass --yes to confirm", file=sys.stderr)
            return EXIT_USAGE, None
        if not _confirm(
            exp, context, choice.name if choice is not None else EXTERNAL_ENGINE, cluster_uid
        ):
            print("cancelled", file=sys.stderr)
            return EXIT_USAGE, None
    engine: Engine | None = None
    try:
        if choice is not None:
            engine = build_engine(
                EngineRequest(
                    context,
                    exp,
                    node_config or tool_config,
                    args.ledger_namespace or default_ledger_namespace(tool_config),
                ),
                choice.spec,
            )
    except EngineError as exc:
        print(f"engine error: {exc}", file=sys.stderr)
        return EXIT_RUN_FAILED, None

    report_out: list[Path] = []

    chosen_by = choice.chosen_by if choice is not None else None

    def lifecycle_after(result: RunResult) -> LifecycleState:
        return state_after_run(
            lifecycle_before,
            approved=approved_by is not None,
            dry_run=result.dry_run,
            verdict=result.verdict.value,
        )

    def checkpoint(provisional: RunResult) -> None:
        # Control-plane faults: the record and its manual undo are on disk before the
        # fault starts, so a run killed outright still leaves evidence and steps.
        provisional.lifecycle_state = lifecycle_after(provisional)
        provisional.engine_chosen_by = chosen_by
        json_path, _ = write_report(provisional, args.report_dir)
        report_out.append(json_path.parent)

    run_id = uuid.uuid4().hex[:12]
    telemetry = RunTelemetry(
        tool_config,
        exp,
        run_id,
        event_apis=lambda: build_event_apis(context),
        headers=otlp_headers,
        dry_run=args.dry_run,
    )

    def on_result(outcome: ProbeResult) -> None:
        telemetry.probe(outcome)
        if verdict_feed is not None:
            verdict_feed.probe(outcome)

    observers: list[RunObserver] = list(telemetry.observers)
    if verdict_feed is not None:
        observers.append(verdict_feed)
        verdict_feed.start(run_id)
    with handle_sigterm():
        result = run_experiment(
            exp,
            engine,
            observe=watches,
            prober=build_prober(exp, args.context),
            dry_run=args.dry_run,
            context=context,
            cluster_uid=cluster_uid,
            expect=args.expect,
            started_by=_started_by(args),
            file_hash=file_hash_value,
            approved_by=approved_by,
            approval_signatures=approval_signatures,
            checkpoint=checkpoint if control_plane else None,
            ledger=ledger,
            kill_switch=kill_switch,
            request=request,
            run_id=run_id,
            observers=observers,
            on_result=on_result,
            sleep=_sleep,
            clock=_clock,
        )
    if verdict_feed is not None:
        verdict_feed.finish(result.verdict.value)
    result.lifecycle_state = lifecycle_after(result)
    result.engine_chosen_by = chosen_by
    json_path, md_path = write_report(
        result, args.report_dir, out_dir=report_out[0] if report_out else None
    )
    telemetry.finish(result)
    code = EXIT_OK if _succeeded(result, args.expect) else EXIT_RUN_FAILED
    if result.restore is not None and result.restore.manual_actions:
        print("MANUAL RESTORE NEEDED: Tremor could not undo the fault. Run:", file=sys.stderr)
        for step in result.restore.manual_actions:
            print(f"  {step}", file=sys.stderr)
    if result.ledger is not None and result.ledger.state == "open":
        print(
            f"fault ledger: {result.ledger.entry} is still open ({result.ledger.detail}); "
            f"run: tremor recover --run-id {result.run_id}",
            file=sys.stderr,
        )
    summary: dict[str, object] = {
        "experiment": exp.metadata.name,
        "status": result.status.value,
        "verdict": result.verdict.value,
        "restoreOk": None if result.restore is None else result.restore.ok,
        "restoreSeconds": None if result.restore is None else result.restore.waited_seconds,
        "abortCause": result.abort_cause,
        "lifecycleState": result.lifecycle_state.value,
        "runId": result.run_id,
        "ledgerState": None if result.ledger is None else result.ledger.state,
        "abortReason": result.abort_reason,
        "error": result.error,
        "reportJson": str(json_path),
        "reportMd": str(md_path),
        "exitCode": code,
    }
    if on_outcome is not None:
        on_outcome(summary)
    if args.sink and secret:
        delivery = deliver(
            args.sink, build_event(result, args.sink_format), secret, args.sink_format
        )
        result.sink = delivery
        json_path.write_text(
            result.model_dump_json(indent=2, by_alias=True) + "\n", encoding="utf-8"
        )
        if not delivery.delivered:
            print(f"sink: not delivered after {delivery.attempts} attempt(s)", file=sys.stderr)
    _send_to_platforms(args, result, json_path)
    if verdict_feed is not None and (unpublished := verdict_feed.close()) is not None:
        print(f"verdict endpoint: the verdict was not published: {unpublished}", file=sys.stderr)
    for problem in telemetry.close():
        print(problem, file=sys.stderr)
    if args.json:
        print(json.dumps(summary))
        return code, summary
    print(
        f"{exp.metadata.name}: {result.status.value}, verdict {result.verdict.value}, "
        f"lifecycle {result.lifecycle_state.value}"
    )
    if result.abort_reason:
        print(f"  abort:   {result.abort_reason}")
    if result.error:
        print(f"  error:   {result.error}")
    if result.restore is not None:
        print(f"  restore: {'ok' if result.restore.ok else 'FAILED'} ({result.restore.detail})")
    print(f"  report: {md_path}\n  json:   {json_path}")
    return code, summary


def _read_approval_or_none(approvals_dir: str, name: str) -> Approval | None:
    path = approval_path(approvals_dir, name)
    if not path.exists():
        return None
    try:
        return read_approval(path)
    except ApprovalError:
        return None


def lifecycle_of(file: str, exp: Experiment, approvals_dir: str, report_dir: str) -> LifecycleState:
    """The file's contract state from its hash, approval record and past run records."""
    records, _ = load_records(report_dir)
    return current_state(
        exp.metadata.name,
        file_hash(file),
        _read_approval_or_none(approvals_dir, exp.metadata.name),
        records,
    )


def _plan_key(fault: InPodFault | TrafficFault) -> str:
    if isinstance(fault, HttpFault):
        return "http"
    if isinstance(fault, TcpFault):
        return "tcp"
    if isinstance(fault, PodStressFault):
        return "podStress"
    return "containerKill" if isinstance(fault, ContainerKillFault) else "network"


def _plan_engine(exp: Experiment, config: ToolConfig, flag: str | None) -> dict[str, object]:
    """The engine part of a plan. Raises :class:`EngineChoiceError` for a pair that cannot run."""
    try:
        choice = pick_engine(exp, config, flag)
    except EngineChoiceError as exc:
        if exc.named:
            raise
        return {"engine": {"name": None, "problem": str(exc)}}
    if choice is None:
        return {}
    return {
        "engine": {
            "name": choice.name,
            "chosenBy": choice.chosen_by,
            "needs": choice.spec.needs,
            "halt": choice.support.halt,
            "undo": choice.support.undo,
        }
    }


_UNDO_TEXT = {
    "reverts": "undoes the fault itself",
    "heals": "Kubernetes replaces what is lost",
    "none": "CANNOT undo the fault; a person has to",
}


def _engine_text(engine: dict[str, Any]) -> str:
    if engine["name"] is None:
        return f"none yet: {engine['problem']}"
    halt = "stops early on an abort" if engine["halt"] else "over at once, so nothing to stop"
    return f"{engine['name']}, chosen by {engine['chosenBy']}; {_UNDO_TEXT[engine['undo']]}; {halt}"


def build_plan(
    file: str,
    exp: Experiment,
    approvals_dir: str,
    report_dir: str = DEFAULT_REPORT_DIR,
    *,
    config: ToolConfig,
    engine: str | None = None,
) -> dict[str, object]:
    """What a run would do. Raises :class:`EngineChoiceError` if its engine cannot do it."""
    br = exp.blast_radius
    hosts = sorted(exp.steady_state.allowed_hosts)
    plan: dict[str, object] = {
        "schemaVersion": PLAN_SCHEMA_VERSION,
        "experiment": exp.metadata.name,
        "file": file,
        "fileHash": file_hash(file),
        "hypothesis": exp.hypothesis,
        "fault": exp.fault.type,
        **_plan_engine(exp, config, engine),
        "blastRadius": br.model_dump(by_alias=True),
        "nodes": list(exp.nodes.names) if exp.nodes is not None else [],
        **(
            {"controlPlane": {"component": exp.fault.component, "node": exp.fault.node}}
            if isinstance(exp.fault, ControlPlaneStopFault)
            else {}
        ),
        **(
            {
                _plan_key(exp.fault): {
                    "summary": exp.fault.summary(),
                    **exp.fault.model_dump(
                        by_alias=True, exclude={"type", "engine"}, exclude_none=True
                    ),
                }
            }
            if isinstance(exp.fault, InPodFault | TrafficFault)
            else {}
        ),
        **(
            {
                "external": {
                    "summary": exp.fault.summary(),
                    **exp.fault.model_dump(by_alias=True, exclude={"type"}),
                }
            }
            if isinstance(exp.fault, ExternalFault)
            else {}
        ),
        "durationSeconds": exp.duration_seconds,
        "probes": [
            {
                "name": p.name,
                "type": p.type,
                **(
                    {"reads": p.summary(), "namespace": p.namespace or br.namespace}
                    if isinstance(p, KubernetesProbe)
                    else {"url": p.url}
                ),
            }
            for p in exp.steady_state.probes
        ],
        "probeHosts": hosts,
        "abortConditions": [
            {"probe": a.probe, "consecutiveFailures": a.consecutive_failures}
            for a in exp.abort_conditions
        ],
        "approved": False,
        "approvedBy": None,
        "lifecycleState": lifecycle_of(file, exp, approvals_dir, report_dir).value,
    }
    if exp.schedule is not None:
        plan["schedule"] = {
            **exp.schedule.model_dump(mode="json", by_alias=True),
            # The Experiment's UID decides random times, and a file has none.
            "nextRuns": [t.isoformat() for t in exp.schedule.upcoming(3)]
            if exp.schedule.random is None
            else None,
        }
    record = _read_approval_or_none(approvals_dir, exp.metadata.name)
    if record is not None and record.file_hash == plan["fileHash"]:
        plan["approved"] = True
        plan["approvedBy"] = record.approved_by
    return plan


def _cmd_plan(args: argparse.Namespace) -> int:
    exp = _load(args.file)
    if exp is None:
        return EXIT_USAGE
    config = _tool_config_or_none()
    if config is None:
        return EXIT_USAGE
    try:
        plan = build_plan(
            args.file,
            exp,
            args.approvals_dir,
            args.report_dir,
            config=config,
            engine=args.engine,
        )
    except EngineChoiceError as exc:
        print(f"{args.file}: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.json:
        print(json.dumps(plan))
        return EXIT_OK
    state = f"approved by {plan['approvedBy']}" if plan["approved"] else "not approved"
    reads = "".join(
        f"  reads:       {p.summary()}\n"
        for p in exp.steady_state.probes
        if isinstance(p, KubernetesProbe)
    )
    engine = plan.get("engine")
    injects = f"  engine:      {_engine_text(engine)}\n" if isinstance(engine, dict) else ""
    print(
        f"{exp.metadata.name}: {_target_text(exp)} for {exp.duration_seconds}s\n{injects}"
        f"  probe hosts: {', '.join(sorted(exp.steady_state.allowed_hosts)) or 'none'}\n{reads}"
        f"  file hash:   {plan['fileHash']}\n  status:      {state}\n"
        f"  lifecycle:   {plan['lifecycleState']}"
    )
    if exp.schedule is not None:
        zone = ZoneInfo(exp.schedule.time_zone)
        if exp.schedule.random is None:
            times = ", ".join(show(t, zone) for t in exp.schedule.upcoming(3))
        else:
            times = "the runner picks them; its status shows the next one"
        print(
            f"  schedule:    {exp.schedule.describe()}; in-cluster runner only\n"
            f"  next runs:   {times or 'none, the schedule has ended'}"
        )
    return EXIT_OK


def _describe_engine(registry: EngineRegistry, name: str) -> dict[str, Any]:
    entry: dict[str, Any] = {"name": name, "source": registry.source(name)}
    try:
        spec = registry.load(name)
    except EngineLoadError as exc:
        return {**entry, "problem": str(exc)}
    return {
        **entry,
        "needs": spec.needs,
        "faults": {
            fault_type: {
                "halt": support.halt,
                "undo": support.undo,
                "fields": sorted(support.fields),
            }
            for fault_type, support in sorted(spec.faults.items())
        },
    }


def _cmd_engines(args: argparse.Namespace) -> int:
    config = _tool_config_or_none()
    if config is None:
        return EXIT_USAGE
    registry = EngineRegistry(config)
    allowed = config.engines.allowed
    engines = [
        {**_describe_engine(registry, name), "allowed": allowed is None or name in allowed}
        for name in registry.names()
    ]
    broken = [e for e in engines if "problem" in e]
    if args.json:
        print(json.dumps({"engines": engines, "ignored": registry.ignored()}))
        return EXIT_RUN_FAILED if broken else EXIT_OK
    for engine in engines:
        if "problem" in engine:
            continue
        note = "" if engine["allowed"] else ", not in engines.allowed"
        print(f"{engine['name']} ({engine['source']}{note}): needs {engine['needs']}")
        for fault_type, support in engine["faults"].items():
            stops = "stops early" if support["halt"] else "over at once"
            print(f"  {fault_type:<20} {support['undo']:<8} {stops}")
    for line in [*registry.ignored(), *(e["problem"] for e in broken)]:
        print(line, file=sys.stderr)
    return EXIT_RUN_FAILED if broken else EXIT_OK


def _cmd_schema(_: argparse.Namespace) -> int:
    print(json.dumps(RunResult.model_json_schema(by_alias=True, mode="serialization"), indent=2))
    return EXIT_OK


def _tool_config_or_none() -> ToolConfig | None:
    """The tool config, or None after printing why it cannot be used."""
    try:
        return load_tool_config()
    except ToolConfigError as exc:
        print(
            f"tool config: {exc}\nRun tremor config check to see every problem; nothing was done",
            file=sys.stderr,
        )
        return None


def _cmd_approve(args: argparse.Namespace) -> int:
    tool_config = _tool_config_or_none()
    if tool_config is None:
        return EXIT_USAGE
    if args.countersign and not args.sign_with:
        print("--countersign needs --sign-with", file=sys.stderr)
        return EXIT_USAGE
    if not tool_config.approvals.allows(args.by):
        print(
            f"{args.by!r} is not in approvals.approvers in the tool config "
            f"({default_config_path()}); nothing was approved",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.as_resource:
        return resources_cli.approve_as_resource(args, tool_config.approvals)
    if args.on_demand_runs is not None or args.until:
        print("--on-demand-runs and --until need --as-resource", file=sys.stderr)
        return EXIT_USAGE
    if args.sign_with or args.countersign:
        print("--sign-with and --countersign need --as-resource", file=sys.stderr)
        return EXIT_USAGE
    try:
        path = write_approval(args.file, args.approvals_dir, approved_by=args.by, note=args.note)
    except ApprovalError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    record = read_approval(path)
    if args.json:
        print(
            json.dumps(
                {
                    "experiment": record.experiment,
                    "fileHash": record.file_hash,
                    "approvedBy": record.approved_by,
                    "lifecycleState": LifecycleState.REVIEW.value,
                    "path": str(path),
                }
            )
        )
    else:
        print(f"approved {record.experiment} ({record.file_hash}) by {record.approved_by}: {path}")
    return EXIT_OK


def _cmd_findings(args: argparse.Namespace) -> int:
    records, skipped = load_records(args.report_dir)
    findings = derive_findings(records)
    path = write_findings(findings, args.findings_dir)
    if args.json:
        print(json.dumps(findings_document(findings), indent=2))
    else:
        for f in findings:
            context = f" ({f.context})" if f.context else ""
            print(f"{f.id}  {f.kind.value}  {f.experiment}{context}  x{f.occurrences}")
        print(f"{len(findings)} findings from {len(records)} runs: {path}")
        if skipped:
            print(f"skipped {skipped} unreadable or unknown-version report files", file=sys.stderr)
    return EXIT_OK


def _item_label(item_id: str) -> str:
    return f"#{item_id}" if item_id.isdigit() else item_id


def _build_tracker(args: argparse.Namespace) -> Tracker | None:
    """The tracker named on the command line, or None after printing why not."""
    if args.jira_project:
        from tremor.jira import JIRA_EMAIL_ENV, JIRA_TOKEN_ENV, JiraTracker, load_extra_fields

        if not args.jira_site:
            print("--jira-project needs --jira-site", file=sys.stderr)
            return None
        email = os.environ.get(JIRA_EMAIL_ENV, "")
        jira_token = os.environ.get(JIRA_TOKEN_ENV, "")
        if not args.dry_run and not (email and jira_token):
            print(
                f"creating Jira items needs {JIRA_EMAIL_ENV} and {JIRA_TOKEN_ENV}; "
                "nothing was sent",
                file=sys.stderr,
            )
            return None
        extra = load_extra_fields(Path(args.jira_fields)) if args.jira_fields else None
        return JiraTracker(
            args.jira_site,
            args.jira_project,
            email,
            jira_token,
            issue_type=args.jira_issue_type,
            extra_fields=extra,
        )
    token = os.environ.get(TRACKER_TOKEN_ENV, "")
    if not args.dry_run and not token:
        print(f"creating items needs {TRACKER_TOKEN_ENV}; nothing was sent", file=sys.stderr)
        return None
    return GitHubTracker(args.repo, token)


def _apply_config_tracker(args: argparse.Namespace) -> bool:
    """Fill the tracker from the tool config when no flag names one. False if none."""
    if args.repo or args.jira_project:
        return True
    config = _tool_config_or_none()
    if config is None:
        return False
    if config.trackers.github is not None:
        args.repo = config.trackers.github.repo
        return True
    jira = config.trackers.jira
    if jira is not None:
        args.jira_site = jira.site
        args.jira_project = jira.project
        args.jira_issue_type = jira.issue_type
        args.jira_fields = jira.fields_file
        return True
    print(
        "no tracker: give --repo or --jira-project, or set trackers in the tool config "
        f"({default_config_path()})",
        file=sys.stderr,
    )
    return False


def _repo_or_config(args: argparse.Namespace) -> str | None:
    """--repo, else trackers.github.repo from the tool config, else None after saying why."""
    if args.repo:
        return str(args.repo)
    config = _tool_config_or_none()
    if config is None:
        return None
    if config.trackers.github is not None:
        return config.trackers.github.repo
    print(
        "no repository: give --repo, or set trackers.github.repo in the tool config "
        f"({default_config_path()})",
        file=sys.stderr,
    )
    return None


def _cmd_track(args: argparse.Namespace) -> int:
    if not _apply_config_tracker(args):
        return EXIT_USAGE
    path = Path(args.findings_dir) / FINDINGS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        findings = [Finding.model_validate(f) for f in data["findings"]]
    except (OSError, ValueError, KeyError) as exc:
        print(
            f"cannot read findings from {path}: {exc}; run tremor findings first", file=sys.stderr
        )
        return EXIT_USAGE
    drafter = None
    if args.draft_command:
        try:
            drafter = CommandDrafter(args.draft_command)
        except DraftError as exc:
            print(f"draft: {exc}", file=sys.stderr)
            return EXIT_USAGE
    try:
        tracker = _build_tracker(args)
        if tracker is None:
            return EXIT_USAGE
        results = track_findings(findings, tracker, dry_run=args.dry_run, drafter=drafter)
    except TrackerError as exc:
        print(f"tracker: {exc}", file=sys.stderr)
        return EXIT_RUN_FAILED
    for r in results:
        if r.draft_note:
            print(f"note: {r.draft_note} ({r.finding_id})", file=sys.stderr)
        if r.dry_run:
            print(f"would create: {r.title} ({r.finding_id})")
        elif r.created and r.ref is not None:
            print(f"created {_item_label(r.ref.id)}: {r.title} ({r.finding_id})")
        elif r.ref is not None:
            print(f"already tracked {_item_label(r.ref.id)}: {r.title} ({r.finding_id})")
    return EXIT_OK


#: Tests swap in recorded responses here. None means real HTTPS calls to GitHub.
_tracker_transport: Transport | None = None


def _load_findings(findings_dir: str) -> list[Finding] | None:
    path = Path(findings_dir) / FINDINGS_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return [Finding.model_validate(f) for f in data["findings"]]
    except (OSError, ValueError, KeyError) as exc:
        print(
            f"cannot read findings from {path}: {exc}; run tremor findings first", file=sys.stderr
        )
        return None


def _reading_tracker(repo: str) -> GitHubTracker | None:
    token = os.environ.get(TRACKER_TOKEN_ENV, "")
    if not token:
        print(f"reading item status needs {TRACKER_TOKEN_ENV}; nothing was sent", file=sys.stderr)
        return None
    try:
        return GitHubTracker(repo, token, transport=_tracker_transport)
    except TrackerError as exc:
        print(f"tracker: {exc}", file=sys.stderr)
        return None


def _cmd_status(args: argparse.Namespace) -> int:
    findings = _load_findings(args.findings_dir)
    if findings is None:
        return EXIT_USAGE
    repo = _repo_or_config(args)
    if repo is None:
        return EXIT_USAGE
    tracker = _reading_tracker(repo)
    if tracker is None:
        return EXIT_USAGE
    try:
        states = read_back(findings, tracker)
        outcomes = last_outcomes(args.findings_dir)
    except (TrackerError, VerificationError, ValueError) as exc:
        print(f"tracker: {exc}", file=sys.stderr)
        return EXIT_RUN_FAILED
    checked_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc = status_document(states, checked_at, outcomes)
    path = write_status(doc, args.findings_dir)
    if args.json:
        print(json.dumps(doc, indent=2))
        return EXIT_OK
    for item in doc["items"]:
        where = f"#{item['itemId']}" if item["itemId"] else "not tracked"
        status = item["status"] or "-"
        verified = f"  ({item['verification']})" if item["verification"] else ""
        print(f"{item['findingId']}  {where}  {status}{verified}")
    print(f"{len(doc['items'])} findings checked: {path}")
    return EXIT_OK


def _load_run_record(target: str) -> dict[str, object] | None:
    path = Path(target)
    if path.is_dir():
        path = path / "report.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"cannot read run record {path}: {exc}", file=sys.stderr)
        return None
    if not isinstance(data, dict):
        print(f"{path} is not a run record", file=sys.stderr)
        return None
    data["_path"] = str(path.parent)
    return data


def _cmd_verify(args: argparse.Namespace) -> int:
    record = _load_run_record(args.report)
    findings = _load_findings(args.findings_dir)
    if record is None or findings is None:
        return EXIT_USAGE
    repo = _repo_or_config(args)
    if repo is None:
        return EXIT_USAGE
    tracker = _reading_tracker(repo)
    if tracker is None:
        return EXIT_USAGE
    try:
        results = verify_run(
            record, findings, tracker, ledger_dir=args.findings_dir, dry_run=args.dry_run
        )
    except VerificationError as exc:
        print(f"verify: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except TrackerError as exc:
        print(f"tracker: {exc}", file=sys.stderr)
        return EXIT_RUN_FAILED
    if args.json:
        doc = [
            {
                "findingId": r.finding_id,
                "itemId": r.ref.id if r.ref else None,
                "itemUrl": r.ref.url if r.ref else None,
                "outcome": r.outcome.value,
                "reason": r.reason,
                "dryRun": r.dry_run,
            }
            for r in results
        ]
        print(json.dumps({"results": doc}, indent=2))
        return EXIT_OK
    for r in results:
        item = f" #{r.ref.id}" if r.ref else ""
        prefix = "would have " if r.dry_run and r.outcome.value != "skipped" else ""
        print(f"{prefix}{r.outcome.value}{item}: {r.finding_id} ({r.reason})")
    if not results:
        print("no findings for this experiment and context")
    return EXIT_OK


DEFAULT_CONFIRM_DIR = str(Path.home() / ".tremor" / "confirmations")


def _cmd_confirm(args: argparse.Namespace) -> int:
    from datetime import datetime, timezone

    from tremor.confirm import ConfirmError, create_confirmation

    if _load(args.file) is None:
        return EXIT_USAGE
    try:
        require_approval(args.file, args.approvals_dir)
        token = create_confirmation(
            args.file,
            args.context,
            args.confirm_dir,
            now=datetime.now(timezone.utc),
            ttl=timedelta(minutes=args.minutes),
        )
    except (ApprovalError, ConfirmError) as exc:
        print(f"not confirmed: {exc}", file=sys.stderr)
        return EXIT_USAGE
    print(token)
    print(
        f"single-use, valid {args.minutes} minutes, for context {args.context!r}. "
        "Give it to the run tool once and do not share it.",
        file=sys.stderr,
    )
    return EXIT_OK


def _cmd_observe(args: argparse.Namespace) -> int:
    import threading

    from tremor.observe import VerdictState, serve_verdict

    exp = _load(args.file)
    if exp is None:
        return EXIT_USAGE
    context, cluster_uid = _observed_cluster(args, exp)
    state = VerdictState(exp)
    server = None
    if args.verdict_port is not None:
        server = serve_verdict(state, args.verdict_bind, args.verdict_port)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with handle_sigterm():
            result = run_experiment(
                exp,
                None,
                prober=build_prober(exp, args.context),
                observe=True,
                context=context,
                cluster_uid=cluster_uid,
                started_by=args.started_by or os.environ.get("TREMOR_STARTED_BY") or None,
                on_result=state.add,
                sleep=_sleep,
                clock=_clock,
            )
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
    state.finish(result.verdict.value)
    write_report(result, args.report_dir)
    print(
        f"{exp.metadata.name}: {result.verdict.value} (observe mode: fault injected by an "
        "external tool, blast radius not enforced, no abort)"
    )
    return EXIT_OK if result.verdict is Verdict.HELD else EXIT_RUN_FAILED


def _utc_offset(value: str) -> timedelta:
    """``+01:00``, ``-03:30`` or ``Z``, as at the end of a timestamp."""
    match = re.fullmatch(r"([+-])([01]\d):([0-5]\d)", value)
    if value == "Z":
        return timedelta()
    if match is None:
        raise argparse.ArgumentTypeError(f"{value!r} is not a UTC offset such as +01:00 or Z")
    ahead = timedelta(hours=int(match[2]), minutes=int(match[3]))
    return -ahead if match[1] == "-" else ahead


def _cmd_attack_judge(args: argparse.Namespace) -> int:
    import json

    from tremor.attack_judge import ArtexError, judge_report

    report = Path(args.report)
    try:
        namespace = str(json.loads(report.read_text(encoding="utf-8"))["namespace"])
        out = judge_report(report, args.artex, namespace=namespace)
    except (ArtexError, OSError, KeyError, ValueError) as exc:
        print(f"attack-judge: {exc}", file=sys.stderr)
        return EXIT_USAGE
    judged = json.loads(out.read_text(encoding="utf-8"))
    print(f"judged report written: {out}")
    print(f"verdict: {judged['verdict']}")
    for step in judged["steps"]:
        print(f"  {step['step']}: {step['detection']}")
    return EXIT_OK if judged["verdict"] == "upheld" else EXIT_RUN_FAILED


def _cmd_attack_install_sensor(args: argparse.Namespace) -> int:
    """Print the Tetragon sensor bundle. Never calls the Kubernetes API: see attack_sensor.py."""
    from tremor.attack_sensor import sensor_bundle

    if not args.approved:
        print(
            "refused: this needs --approved; nothing was printed. Tetragon is a privileged, "
            "node-wide agent, so review attack_sensor.py before approving it",
            file=sys.stderr,
        )
        return EXIT_USAGE
    print(sensor_bundle(args.namespace))
    return EXIT_OK


def _cmd_krkn_ai(args: argparse.Namespace) -> int:
    from tremor.krkn_ai import KrknAiError, load_run, load_watch, record_scenarios

    try:
        run = load_run(args.results, utc_offset=args.utc_offset)
        records = record_scenarios(run, [load_watch(path) for path in args.watch])
    except KrknAiError as exc:
        print(f"krkn-ai: {exc}", file=sys.stderr)
        return EXIT_USAGE
    rows: list[dict[str, object]] = []
    for record in records:
        path, _ = write_report(
            record, args.report_dir, out_dir=run_directory(record, args.report_dir)
        )
        if record.scenario is None:
            raise RuntimeError("a scenario's record must name it")
        rows.append(
            {
                "scenario": record.scenario.id,
                "generation": record.scenario.generation,
                "name": record.scenario.name,
                "verdict": record.verdict.value,
                "error": record.error,
                "reportJson": str(path),
            }
        )
    if args.json:
        print(json.dumps({"run": run.run_id, "scenarios": rows, "reused": run.reused}))
        return EXIT_OK
    for row in rows:
        why = f" ({row['error']})" if row["error"] else ""
        print(f"scenario {row['scenario']} ({row['name']}): {row['verdict']}{why}")
        print(f"  json: {row['reportJson']}")
    for copy, original in run.reused.items():
        print(f"scenario {copy}: reused the result of {original}, so nothing ran")
    return EXIT_OK


def _cmd_mcp(args: argparse.Namespace) -> int:
    if not args.http:
        used = [
            flag
            for flag, value in (
                ("--host", args.host),
                ("--port", args.port),
                ("--allow-remote", args.allow_remote),
                ("--allowed-host", args.allowed_host),
                ("--allowed-origin", args.allowed_origin),
                ("--tls-cert", args.tls_cert),
                ("--tls-key", args.tls_key),
                ("--health-port", args.health_port),
            )
            if value
        ]
        if used:
            print(f"{', '.join(used)} need --http", file=sys.stderr)
            return EXIT_USAGE
    else:
        return _cmd_mcp_http(args)
    try:
        config = load_tool_config()
    except ToolConfigError as exc:
        print(f"tool config: {exc}", file=sys.stderr)
        return EXIT_USAGE
    github = None
    if config.github_runs is not None:
        from tremor.github_runs import TOKEN_ENV, GitHubRunError, GitHubRuns

        token = os.environ.get(TOKEN_ENV, "")
        if not token:
            print(
                f"githubRuns is set in Tremor's tool config, so set {TOKEN_ENV} too",
                file=sys.stderr,
            )
            return EXIT_USAGE
        try:
            github = GitHubRuns(config.github_runs.to_run_config(), token)
        except GitHubRunError as exc:
            print(f"githubRuns: {exc}", file=sys.stderr)
            return EXIT_USAGE
    try:
        source = console_server.report_source(args) if args.bucket else None
    except SourceError as exc:
        print(f"mcp: {exc}", file=sys.stderr)
        return EXIT_USAGE
    server = mcp_server.MCPServer(
        report_dir=args.report_dir,
        findings_dir=args.findings_dir,
        approvals_dir=args.approvals_dir,
        experiments_dir=args.experiments_dir,
        confirm_dir=args.confirm_dir,
        source=source,
        reports_only=args.reports_only,
        allowed_contexts=effective_allowlist(config, args.allow_context),
        read_cluster_uid=read_cluster_uid,
        github_runs=github,
    )
    mcp_server.serve(server, sys.stdin, sys.stdout)
    return EXIT_OK


def _cmd_mcp_http(args: argparse.Namespace) -> int:
    if args.allow_context:
        print(
            "the run tool is not offered over HTTP, so --allow-context has no effect; "
            "use stdio (tremor mcp without --http) for run_approved",
            file=sys.stderr,
        )
        return EXIT_USAGE
    try:
        source = console_server.report_source(args) if args.bucket else None
    except (SourceError, ToolConfigError) as exc:
        print(f"mcp --http: {exc}", file=sys.stderr)
        return EXIT_USAGE
    server = mcp_server.MCPServer(
        report_dir=args.report_dir,
        findings_dir=args.findings_dir,
        approvals_dir=args.approvals_dir,
        experiments_dir=args.experiments_dir,
        confirm_dir=args.confirm_dir,
        allowed_contexts=[],
        read_only=True,
        source=source,
        reports_only=args.reports_only,
    )
    settings = mcp_http.HTTPSettings(
        host=args.host or mcp_http.DEFAULT_HOST,
        port=mcp_http.DEFAULT_PORT if args.port is None else args.port,
        token=os.environ.get(mcp_http.TOKEN_ENV),
        allow_remote=args.allow_remote,
        allowed_hosts=tuple(args.allowed_host),
        allowed_origins=tuple(args.allowed_origin),
        tls_cert=args.tls_cert,
        tls_key=args.tls_key,
    )
    health = None
    try:
        httpd = mcp_http.make_http_server(server, settings)
        if args.health_port is not None:
            health = console_server.make_health_server(server.index, args.health_port)
    except mcp_http.HTTPConfigError as exc:
        print(f"mcp --http: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except OSError as exc:
        print(f"mcp --http: cannot bind: {exc}", file=sys.stderr)
        return EXIT_USAGE
    scheme = "https" if settings.tls_cert else "http"
    host, port = str(httpd.server_address[0]), int(httpd.server_address[1])
    shown = f"[{host}]" if ":" in host else host
    tools = "report" if args.reports_only else "read"
    print(f"serving {tools} tools on {scheme}://{shown}:{port}{mcp_http.ENDPOINT}", file=sys.stderr)
    if health is not None:
        threading.Thread(target=health.serve_forever, daemon=True).start()
    try:
        # As PID 1 in a pod, SIGTERM is ignored unless something handles it.
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        if health is not None:
            health.server_close()
    return EXIT_OK


def _read_json(path: str) -> object:
    if path == "-":
        return json.load(sys.stdin)
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _cmd_fis(args: argparse.Namespace) -> int:
    from tremor.fis import FisError, build_fis_client, handle_state_change

    exp = _load(args.file)
    if exp is None:
        return EXIT_USAGE
    try:
        event = _read_json(args.event)
    except (OSError, ValueError) as exc:
        print(f"could not read event: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if not isinstance(event, dict):
        print("event must be a JSON object", file=sys.stderr)
        return EXIT_USAGE
    context, cluster_uid = _observed_cluster(args, exp)
    client = build_fis_client() if args.stop_on_refute else None
    try:
        with handle_sigterm():
            outcome = handle_state_change(
                exp,
                event,
                fis_experiment_id=args.fis_experiment_id,
                client=client,
                stop_on_refute=args.stop_on_refute,
                prober=build_prober(exp, args.context),
                context=context,
                cluster_uid=cluster_uid,
                sleep=_sleep,
                clock=_clock,
            )
    except FisError as exc:
        print(f"FIS error: {exc}", file=sys.stderr)
        return EXIT_RUN_FAILED
    if outcome.result is None:
        print("ignored: event is not a running state change for this experiment")
        return EXIT_OK
    write_report(outcome.result, args.report_dir)
    print(f"{exp.metadata.name}: {outcome.result.verdict.value} (observe mode, AWS FIS)")
    if outcome.stopped_status is not None:
        print(f"FIS StopExperiment requested, status now: {outcome.stopped_status}")
    return EXIT_OK if outcome.result.verdict is Verdict.HELD else EXIT_RUN_FAILED


def _cmd_chaos_studio(args: argparse.Namespace) -> int:
    exp = _load(args.file)
    if exp is None:
        return EXIT_USAGE
    if args.cancel_on_abort and not exp.abort_conditions:
        print(
            "--cancel-on-abort needs abortConditions in the experiment file: they decide when "
            "to cancel",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if args.poll_seconds < chaos_studio.MIN_POLL_SECONDS or args.wait_seconds < 1:
        print(
            f"--poll-seconds must be at least {chaos_studio.MIN_POLL_SECONDS}, "
            "and --wait-seconds at least 1",
            file=sys.stderr,
        )
        return EXIT_USAGE
    try:
        client = chaos_studio.ChaosStudioClient(
            chaos_studio.parse_resource_id(args.resource_id),
            chaos_studio.azure_token(args.management_url),
            management_url=args.management_url,
        )
    except chaos_studio.ChaosStudioError as exc:
        print(f"Chaos Studio: {exc}", file=sys.stderr)
        return EXIT_USAGE
    watch = chaos_studio.ChaosStudioWatch(
        client,
        cancel_on_abort=args.cancel_on_abort,
        poll_seconds=args.poll_seconds,
        wait_seconds=args.wait_seconds,
        settle_seconds=exp.restore.timeout_seconds,
        sleep=_sleep,
        clock=_clock,
        on_ready=lambda text: print(f"{exp.metadata.name}: {text}", file=sys.stderr, flush=True),
    )
    context, cluster_uid = _observed_cluster(args, exp)
    with handle_sigterm():
        result = run_experiment(
            exp,
            None,
            prober=build_prober(exp, args.context),
            observe=True,
            external=watch,
            context=context,
            cluster_uid=cluster_uid,
            sleep=_sleep,
            clock=_clock,
        )
    result = result.model_copy(update={"started_by": watch.started_by})
    write_report(result, args.report_dir)
    print(f"{exp.metadata.name}: {result.verdict.value} (observe mode, Azure Chaos Studio)")
    for line in (result.error, result.halt_note):
        if line:
            print(line, file=sys.stderr)
    return EXIT_OK if result.verdict is Verdict.HELD else EXIT_RUN_FAILED


def _cmd_config_check(args: argparse.Namespace) -> int:
    from tremor.configcheck import check_config, render_text

    report = check_config(args.path)
    if args.json:
        print(json.dumps(report.to_json(), indent=2))
    else:
        print(render_text(report))
        if args.strict and report.valid and report.warnings:
            print("--strict: warnings count as failures")
    return EXIT_OK if report.passes(strict=args.strict) else EXIT_RUN_FAILED


def _add_engine_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--engine",
        metavar="NAME",
        help="what injects the fault; tremor engines lists them. Default: fault.engine in the "
        "experiment, else the tool config's engines section, else kubernetes",
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tremor", description=__doc__)
    parser.add_argument("--version", action="version", version=f"tremor {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    validate = sub.add_parser("validate", help="check an experiment file")
    validate.add_argument("file")
    _add_engine_flag(validate)
    validate.set_defaults(func=_cmd_validate)

    plan = sub.add_parser("plan", help="describe what a run would do, without a cluster")
    plan.add_argument("file")
    plan.add_argument("--json", action="store_true", help="print the plan as JSON")
    plan.add_argument("--approvals-dir", default=DEFAULT_APPROVALS_DIR, help="default: %(default)s")
    plan.add_argument(
        "--report-dir",
        default=DEFAULT_REPORT_DIR,
        help="where past run records are read to find the lifecycle state (default: %(default)s)",
    )
    _add_engine_flag(plan)
    plan.set_defaults(func=_cmd_plan)

    engines = sub.add_parser("engines", help="list the engines and what each one can do")
    engines.add_argument("--json", action="store_true", help="print them as JSON")
    engines.set_defaults(func=_cmd_engines)

    config = sub.add_parser("config", help="work with Tremor's tool config")
    config_sub = config.add_subparsers(dest="config_command", required=True)
    config_check = config_sub.add_parser(
        "check",
        help="validate the tool config offline: every problem with its key, and which "
        "credential variables it needs",
    )
    config_check.add_argument(
        "path",
        nargs="?",
        help=f"config file to check (default: ${CONFIG_ENV}, else ~/.config/tremor/config.yaml)",
    )
    config_check.add_argument("--json", action="store_true", help="print the result as JSON")
    config_check.add_argument(
        "--strict",
        action="store_true",
        help="fail on warnings too, such as an unset credential variable or a missing "
        "certificate file. For checking the config where Tremor runs",
    )
    config_check.set_defaults(func=_cmd_config_check)

    schema = sub.add_parser("schema", help="print the JSON Schema of report.json")
    schema.set_defaults(func=_cmd_schema)

    approve = sub.add_parser("approve", help="record that a person approved this exact file")
    approve.add_argument("file")
    approve.add_argument("--by", required=True, help="name of the person approving")
    approve.add_argument("--note", help="optional note stored with the approval")
    approve.add_argument("--json", action="store_true", help="print the result as JSON")
    approve.add_argument(
        "--approvals-dir", default=DEFAULT_APPROVALS_DIR, help="default: %(default)s"
    )
    approve.add_argument(
        "--as-resource",
        action="store_true",
        help="print an ExperimentApproval resource for the in-cluster runner instead of "
        "writing a record to --approvals-dir",
    )
    approve.add_argument(
        "--approval-name", help="name of the ExperimentApproval (default: generated)"
    )
    approve.add_argument("--namespace", help="namespace of the ExperimentApproval")
    approve.add_argument(
        "--sign-with",
        metavar="KEY",
        help="sign the resource with this SSH key: a private key, or a .pub file whose key is "
        "in your SSH agent. The runner accepts only signed approvals",
    )
    approve.add_argument(
        "--countersign",
        metavar="APPROVAL",
        help="add your signature to this ExperimentApproval file, for the four-eyes rule",
    )
    approve.add_argument(
        "--on-demand-runs",
        type=int,
        metavar="N",
        help="approve up to N runs that other tools ask for, instead of one that starts now; "
        "needs --until",
    )
    approve.add_argument(
        "--until",
        metavar="DATE",
        help="last day an on-demand run may start, in UTC, or an exact time with its offset",
    )
    approve.set_defaults(func=_cmd_approve)

    starters.add_parser(sub)
    kube_monkey.add_parser(sub)
    resources_cli.add_parsers(sub)
    run_resource.add_parser(sub)
    runner_loop.add_parser(sub)
    toxic_timer.add_parser(sub)
    request_cli.add_parser(sub)
    steadybit.add_parser(sub)
    console_server.add_parser(sub, DEFAULT_REPORT_DIR)

    findings = sub.add_parser("findings", help="derive findings from past run reports")
    findings.add_argument("--report-dir", default=DEFAULT_REPORT_DIR, help="default: %(default)s")
    findings.add_argument(
        "--findings-dir", default=DEFAULT_FINDINGS_DIR, help="default: %(default)s"
    )
    findings.add_argument("--json", action="store_true", help="print the findings as JSON")
    findings.set_defaults(func=_cmd_findings)

    track = sub.add_parser(
        "track", help="create proposed items for findings on GitHub or Jira Cloud"
    )
    track.add_argument("--findings-dir", default=DEFAULT_FINDINGS_DIR, help="default: %(default)s")
    target = track.add_mutually_exclusive_group()
    target.add_argument(
        "--repo",
        help="owner/name of the GitHub repository for items (default: trackers in the tool config)",
    )
    target.add_argument("--jira-project", metavar="KEY", help="Jira Cloud project key for items")
    track.add_argument(
        "--jira-site", metavar="URL", help="Jira Cloud site, such as https://example.atlassian.net"
    )
    track.add_argument(
        "--jira-issue-type", default="Task", metavar="NAME", help="default: %(default)s"
    )
    track.add_argument(
        "--jira-fields",
        metavar="FILE",
        help="JSON object of extra create fields, for required fields Tremor cannot fill",
    )
    track.add_argument(
        "--dry-run", action="store_true", help="print what would be created; send nothing"
    )
    track.add_argument(
        "--draft-command",
        metavar="CMD",
        help="optional command that writes the item text: finding JSON on stdin, "
        "draft JSON on stdout. Off unless given",
    )
    track.set_defaults(func=_cmd_track)

    status = sub.add_parser("status", help="read back the board status of each finding's item")
    status.add_argument("--findings-dir", default=DEFAULT_FINDINGS_DIR, help="default: %(default)s")
    status.add_argument(
        "--repo", help="owner/name of the repository for items (default: trackers.github.repo)"
    )
    status.add_argument("--json", action="store_true", help="print the status record as JSON")
    status.set_defaults(func=_cmd_status)

    verify = sub.add_parser(
        "verify", help="report an approved run on the done items of the same experiment"
    )
    verify.add_argument("report", help="run directory, or its report.json")
    verify.add_argument("--findings-dir", default=DEFAULT_FINDINGS_DIR, help="default: %(default)s")
    verify.add_argument(
        "--repo", help="owner/name of the repository for items (default: trackers.github.repo)"
    )
    verify.add_argument(
        "--dry-run",
        action="store_true",
        help="read status and say what would change; write nothing",
    )
    verify.add_argument("--json", action="store_true", help="print the results as JSON")
    verify.set_defaults(func=_cmd_verify)

    remediation_cli.add_parser(sub, DEFAULT_FINDINGS_DIR)
    github_runs_cli.add_parser(sub)

    fis = sub.add_parser(
        "fis", help="handle an AWS FIS state-change event by observing the matching experiment"
    )
    fis.add_argument("file")
    fis.add_argument(
        "--context",
        help="kubeconfig context for kubernetes probes. Default: the current one. Not used "
        "without such a probe",
    )
    fis.add_argument("--event", required=True, help="EventBridge event JSON file, or - for stdin")
    fis.add_argument("--fis-experiment-id", required=True, help="the FIS experiment id to match")
    fis.add_argument(
        "--stop-on-refute",
        action="store_true",
        help="call FIS StopExperiment on refutation (needs boto3 and AWS credentials)",
    )
    fis.add_argument("--report-dir", default=DEFAULT_REPORT_DIR, help="default: %(default)s")
    fis.set_defaults(func=_cmd_fis)

    studio = sub.add_parser(
        "chaos-studio",
        help="watch the next execution of an Azure Chaos Studio experiment or scenario",
    )
    studio.add_argument("file")
    studio.add_argument(
        "--resource-id",
        required=True,
        help="Azure resource id of the experiment (classic) or the workspace scenario",
    )
    studio.add_argument(
        "--cancel-on-abort",
        action="store_true",
        help="cancel the execution when an abort condition trips or Tremor is interrupted",
    )
    studio.add_argument(
        "--context",
        help="kubeconfig context for kubernetes probes. Default: the current one. Not used "
        "without such a probe",
    )
    studio.add_argument(
        "--poll-seconds",
        type=int,
        default=chaos_studio.DEFAULT_POLL_SECONDS,
        help="how often to ask Azure. Default: %(default)s",
    )
    studio.add_argument(
        "--wait-seconds",
        type=int,
        default=chaos_studio.DEFAULT_WAIT_SECONDS,
        help="how long to wait for an execution to run. Default: %(default)s",
    )
    studio.add_argument(
        "--management-url",
        default=chaos_studio.MANAGEMENT_URL,
        help="Azure Resource Manager's address, for a cloud other than the public one. "
        "Default: %(default)s",
    )
    studio.add_argument("--report-dir", default=DEFAULT_REPORT_DIR, help="default: %(default)s")
    studio.set_defaults(func=_cmd_chaos_studio)

    observe = sub.add_parser(
        "observe", help="watch probes while an external tool injects a fault; no abort"
    )
    observe.add_argument("file")
    observe.add_argument(
        "--context",
        help="kubeconfig context for kubernetes probes. Default: the current one. Not used "
        "without such a probe",
    )
    observe.add_argument("--report-dir", default=DEFAULT_REPORT_DIR, help="default: %(default)s")
    observe.add_argument("--started-by", help="who or what started the run")
    observe.add_argument(
        "--verdict-bind", default="127.0.0.1", help="address for the verdict endpoint"
    )
    observe.add_argument(
        "--verdict-port",
        type=int,
        help="serve GET /verdict on this port (200 while held, 503 once refuted). "
        "No endpoint unless given",
    )
    observe.set_defaults(func=_cmd_observe)

    attack_judge = sub.add_parser(
        "attack-judge",
        help="judge an attack report against ARTEX's detections, on the machine ARTEX runs on",
    )
    attack_judge.add_argument("report", help="an attack-<experiment>.json report")
    attack_judge.add_argument(
        "--artex",
        default="http://127.0.0.1:8080",
        help="ARTEX's console address. Default: %(default)s",
    )
    attack_judge.set_defaults(func=_cmd_attack_judge)

    install_sensor = sub.add_parser(
        "attack-install-sensor",
        help="print, but never apply, the Tetragon sensor the break-in steps need",
    )
    install_sensor.add_argument("namespace", help="the decoy namespace to scope the policies to")
    install_sensor.add_argument(
        "--approved",
        action="store_true",
        help="print the bundle. Tetragon is a privileged, node-wide agent: review it first",
    )
    install_sensor.set_defaults(func=_cmd_attack_install_sensor)

    krkn_ai = sub.add_parser(
        "krkn-ai", help="record each scenario of a Krkn-AI run that Tremor watched"
    )
    krkn_ai.add_argument(
        "results", help="the directory Krkn-AI wrote for the run: <its --output>/<run uuid>"
    )
    krkn_ai.add_argument(
        "--watch",
        action="append",
        required=True,
        metavar="REPORT_JSON",
        help="report.json of the watch that covered the run. Repeat if several did",
    )
    krkn_ai.add_argument("--report-dir", default=DEFAULT_REPORT_DIR, help="default: %(default)s")
    krkn_ai.add_argument(
        "--utc-offset",
        type=_utc_offset,
        metavar="+HH:MM",
        help="the time zone Krkn-AI ran in. Only needed if its run did not finish; write a "
        "negative one as --utc-offset=-05:00",
    )
    krkn_ai.add_argument("--json", action="store_true", help="print a JSON summary")
    krkn_ai.set_defaults(func=_cmd_krkn_ai)

    mcp = sub.add_parser(
        "mcp", help="serve tools to an agent over MCP: stdio, or read tools over --http"
    )
    stored = mcp.add_mutually_exclusive_group()
    stored.add_argument("--report-dir", default=DEFAULT_REPORT_DIR, help="default: %(default)s")
    stored.add_argument(
        "--bucket",
        action="store_true",
        help="read reports from reports.bucket in the tool config instead",
    )
    mcp.add_argument(
        "--reports-only",
        action="store_true",
        help="offer only the tools that read stored reports: " + ", ".join(mcp_server.REPORT_TOOLS),
    )
    mcp.add_argument("--findings-dir", default=DEFAULT_FINDINGS_DIR, help="default: %(default)s")
    mcp.add_argument("--approvals-dir", default=DEFAULT_APPROVALS_DIR, help="default: %(default)s")
    mcp.add_argument("--experiments-dir", default=".", help="default: %(default)s")
    mcp.add_argument("--confirm-dir", default=DEFAULT_CONFIRM_DIR, help="default: %(default)s")
    mcp.add_argument(
        "--allow-context",
        action="append",
        default=[],
        metavar="CONTEXT",
        help="a kubeconfig context the run tool may target, added to allowedContexts in "
        "Tremor's tool config. Repeat for several. Default: only the tool config's list, "
        "which is empty unless you fill it, so the run tool refuses everything. stdio only",
    )
    http_group = mcp.add_argument_group(
        "Streamable HTTP", f"read tools only. Needs a bearer token in ${mcp_http.TOKEN_ENV}"
    )
    http_group.add_argument(
        "--http", action="store_true", help="serve over Streamable HTTP instead of stdio"
    )
    http_group.add_argument(
        "--host",
        help=f"address to bind. Default: {mcp_http.DEFAULT_HOST}. Others need --allow-remote",
    )
    http_group.add_argument(
        "--port", type=int, help=f"port to bind. Default: {mcp_http.DEFAULT_PORT}"
    )
    http_group.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow a non-loopback --host. Needs --tls-cert and --tls-key",
    )
    http_group.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="NAME",
        help="an extra name accepted in the Host header, such as a DNS name. Repeat for several",
    )
    http_group.add_argument(
        "--allowed-origin",
        action="append",
        default=[],
        metavar="ORIGIN",
        help="a browser Origin to accept, such as https://console.example. Default: none, "
        "so any request carrying an Origin header is refused",
    )
    http_group.add_argument("--tls-cert", metavar="PEM", help="certificate chain for HTTPS")
    http_group.add_argument("--tls-key", metavar="PEM", help="private key for HTTPS")
    http_group.add_argument(
        "--health-port",
        type=int,
        help="also answer /livez and /readyz on this port, on every address, for Kubernetes",
    )
    mcp.set_defaults(func=_cmd_mcp)

    confirm = sub.add_parser(
        "confirm", help="create a single-use token that lets an agent run an approved file"
    )
    confirm.add_argument("file")
    confirm.add_argument("--context", required=True, help="kubeconfig context for the run")
    confirm.add_argument("--minutes", type=int, default=10, help="validity (default: %(default)s)")
    confirm.add_argument("--confirm-dir", default=DEFAULT_CONFIRM_DIR, help="default: %(default)s")
    confirm.add_argument(
        "--approvals-dir", default=DEFAULT_APPROVALS_DIR, help="default: %(default)s"
    )
    confirm.set_defaults(func=_cmd_confirm)

    run = sub.add_parser("run", help="run an experiment and write a report")
    run.add_argument("file")
    run.add_argument("--context", help="kubeconfig context (default: current context)")
    _add_engine_flag(run)
    run.add_argument("--report-dir", default=DEFAULT_REPORT_DIR, help="default: %(default)s")
    run.add_argument("--dry-run", action="store_true", help="select targets, change nothing")
    run.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    run.add_argument(
        "--expect",
        choices=["held", "aborted"],
        default="held",
        help="exit 0 when the hypothesis held (default), or when the run aborted "
        "and the blast radius was restored",
    )
    run.add_argument(
        "--approved",
        action="store_true",
        help="refuse to run unless the file's current bytes have an approval record",
    )
    run.add_argument("--approvals-dir", default=DEFAULT_APPROVALS_DIR, help="default: %(default)s")
    run.add_argument("--json", action="store_true", help="print a one-line JSON summary")
    run.add_argument(
        "--started-by",
        help="who or what started the run, recorded in the report "
        "(default: $TREMOR_STARTED_BY, else not recorded)",
    )
    run.add_argument(
        "--sink",
        metavar="URL",
        help="POST a sanitised, signed event to this https URL when the run finishes. "
        f"Needs {SINK_SECRET_ENV}",
    )
    run.add_argument(
        "--sink-format",
        choices=["json", "cloudevents"],
        default="json",
        help="event format for --sink (default: %(default)s)",
    )
    run.add_argument(
        "--incident-io",
        metavar="URL",
        help="send an alert event to this incident.io HTTP alert source: firing when the run "
        f"is refuted or aborted, resolved when it holds. Needs {INCIDENT_IO_TOKEN_ENV}",
    )
    run.add_argument(
        "--incident-io-page",
        action="store_true",
        help="with --incident-io, mark the alert as paging (metadata.paging=true) so an "
        "incident.io route can match it. The route must be set to page on that match, "
        "because Tremor cannot make incident.io page. Off by default",
    )
    run.add_argument(
        "--pagerduty",
        action="store_true",
        help=f"send a PagerDuty change event (never pages). Needs {PAGERDUTY_ROUTING_KEY_ENV}",
    )
    run.add_argument(
        "--pagerduty-trigger",
        action="store_true",
        help="with --pagerduty, also trigger a PagerDuty alert when the run is refuted, "
        "aborted or fails to restore. Off by default: planned experiments should not page",
    )
    run.add_argument(
        "--komodor",
        metavar="URL",
        help=f"send a Komodor custom event to this endpoint. Needs {KOMODOR_API_KEY_ENV}",
    )
    run.add_argument(
        "--no-config-sinks",
        action="store_true",
        help="ignore the sinks in the tool config for this run; flags given here still apply",
    )
    run.add_argument(
        "--ledger-namespace",
        help="namespace of the fault ledger in the target cluster (default: "
        f"${LEDGER_NAMESPACE_ENV}, else the runner pod's namespace, else {DEFAULT_NAMESPACE})",
    )
    run.set_defaults(func=_cmd_run)

    halt = sub.add_parser(
        "halt",
        help="turn on the kill switch: every run in the cluster stops and restores, and "
        "none starts until tremor resume",
    )
    halt.add_argument("--reason", help="why, recorded on the switch and in each stopped report")
    halt.add_argument("--by", help="who is halting (default: $TREMOR_STARTED_BY)")
    halt.add_argument("--status", action="store_true", help="say whether it is on, change nothing")
    halt.add_argument("--json", action="store_true", help="print the switch's state as JSON")
    halt.set_defaults(func=_cmd_halt)
    resume = sub.add_parser("resume", help="turn off the kill switch, so runs may start again")
    resume.set_defaults(func=_cmd_resume)
    for p in (halt, resume):
        p.add_argument("--context", help="kubeconfig context (default: current context)")
        p.add_argument(
            "--ledger-namespace",
            help="namespace of the fault ledger, which also holds the switch "
            f"(default: ${LEDGER_NAMESPACE_ENV}, else ledger.namespace in the tool config, "
            f"else the pod's namespace, else {DEFAULT_NAMESPACE})",
        )

    rec = sub.add_parser(
        "recover",
        help="undo faults left behind by runs that were killed before they could restore",
    )
    rec.add_argument("--context", help="kubeconfig context (default: current context)")
    rec.add_argument(
        "--ledger-namespace",
        help=f"namespace of the fault ledger (default: ${LEDGER_NAMESPACE_ENV}, else the pod's "
        f"namespace, else {DEFAULT_NAMESPACE})",
    )
    rec.add_argument("--run-id", help="recover only this run")
    rec.add_argument(
        "--force",
        action="store_true",
        help="with --run-id, recover it even though its heartbeat is fresh",
    )
    rec.add_argument("--dry-run", action="store_true", help="say what would be undone")
    rec.add_argument("--list", action="store_true", help="list ledger entries, change nothing")
    rec.add_argument("--prune", action="store_true", help="delete entries already recovered")
    rec.add_argument(
        "--stale-seconds",
        type=float,
        default=DEFAULT_STALE_SECONDS,
        help="a heartbeat older than this means the run is gone (default: %(default)s)",
    )
    rec.add_argument("--by", help="who is recovering (default: $TREMOR_STARTED_BY, else host)")
    rec.add_argument("--json", action="store_true", help="print the result as JSON")
    rec.set_defaults(func=_cmd_recover)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    from tremor.project import ConfigValueError

    args = _parser().parse_args(argv)
    try:
        code: int = args.func(args)
    except ConfigValueError as exc:
        print(f"tremor: {exc}", file=sys.stderr)
        return 2
    return code


if __name__ == "__main__":
    raise SystemExit(main())
