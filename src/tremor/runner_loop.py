"""``tremor runner``: the long-lived Deployment that schedules approved runs.

Each replica tries to hold the leader Lease. Only the holder reconciles, so a
rollout cannot start two Jobs for one approval. On start-up the leader runs
``tremor recover`` to undo faults left open by an earlier pod, then reconciles
every ``pollSeconds``. It recovers again every ``recoverEverySeconds`` if set.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from typing import Any

from tremor.controller import ClusterApi, RunnerContext, reconcile_once
from tremor.lease import LeaseApi, release, try_acquire
from tremor.ledger import LedgerStore
from tremor.metrics import RunnerMetrics, serve_metrics
from tremor.toolconfig import ToolConfig
from tremor.verdict import VerdictConfigError, VerdictStore, read_tokens, serve_verdicts

log = logging.getLogger("tremor.runner")

LEADER_LEASE = "tremor-runner"
LEASE_SECONDS = 30
IMAGE_ENV = "TREMOR_RUNNER_IMAGE"


def default_image_from_env() -> str | None:
    value = os.environ.get(IMAGE_ENV, "").strip()
    return value or None


def holder_name() -> str:
    return os.environ.get("HOSTNAME") or f"tremor-runner-{socket.gethostname()}-{os.getpid()}"


def _recover(namespace: str) -> int:
    """Run ``tremor recover`` for the namespace's ledger. Returns its exit code."""
    from tremor import cli

    return cli.main(["recover", "--ledger-namespace", namespace, "--by", "tremor-runner"])


def serve(
    api: ClusterApi,
    leases: LeaseApi,
    *,
    namespace: str,
    config: ToolConfig,
    holder: str,
    default_image: str | None,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    sleep: Callable[[float], None] = time.sleep,
    should_stop: Callable[[], bool] = lambda: False,
    metrics: RunnerMetrics | None = None,
    ledger: LedgerStore | None = None,
) -> None:
    """Run until ``should_stop`` returns True, then give up the leader Lease.

    ``metrics``, if given, counts what each pass finished, and reads ``ledger`` for the
    faults still open.
    """
    settings = config.runner
    ctx = RunnerContext(
        namespace=namespace, config=config, holder=holder, default_image=default_image
    )
    recover_due = True
    elapsed = 0.0
    next_recover = float(settings.recover_every_seconds) or float("inf")
    leading = False
    try:
        while not should_stop():
            now = clock()
            if recover_due:
                _recover(namespace)
                recover_due = False
            held = try_acquire(
                leases,
                namespace,
                LEADER_LEASE,
                holder=holder,
                duration_seconds=LEASE_SECONDS,
                now=now,
            )
            if metrics is not None:
                metrics.set_leading(held.acquired)
            if held.acquired:
                if not leading:
                    log.info("leading as %s", holder)
                leading = True
                result = reconcile_once(api, leases, ctx, now=now)
                if result.needs_recover:
                    recover_due = True
                if metrics is not None:
                    metrics.observe(result)
                    if ledger is not None:
                        metrics.read_ledger(ledger, now)
            else:
                if leading:
                    log.warning("lost the leader Lease to %s", held.holder)
                leading = False
            if elapsed >= next_recover:
                recover_due = True
                next_recover = elapsed + settings.recover_every_seconds
            sleep(settings.poll_seconds)
            elapsed += settings.poll_seconds
    finally:
        release(leases, namespace, LEADER_LEASE, holder=holder)


def start_metrics(config: ToolConfig) -> tuple[RunnerMetrics | None, ThreadingHTTPServer | None]:
    """Start the metrics endpoint if the tool config asks for one."""
    settings = config.telemetry.metrics
    if settings is None:
        return None, None
    metrics = RunnerMetrics()
    server = serve_metrics(metrics, settings.port)
    log.info("serving metrics on port %d", settings.port)
    return metrics, server


def start_verdicts(
    config: ToolConfig,
    build_store: Callable[[], VerdictStore],
    environ: Mapping[str, str] | None = None,
) -> ThreadingHTTPServer | None:
    """Start the verdict endpoint if the tool config asks for one.

    Every replica serves it, leading or not. Raises :class:`VerdictConfigError` without a
    usable token.
    """
    settings = config.verdict_endpoint
    if settings is None:
        return None
    server = serve_verdicts(build_store(), settings.port, read_tokens(environ))
    log.info("serving verdicts on port %d", settings.port)
    return server


def preflight(api: ClusterApi, namespace: str) -> str | None:
    """None if the cluster serves Experiments in this runner's group, else why not.

    A 404 on the list means no CRD for the group is installed: the CRDs were never
    applied, or the group was changed after they were. Other errors are left to
    the poll loop, which logs and retries them.
    """
    from tremor.apigroup import api_group

    try:
        api.list_experiments(namespace)
    except Exception as exc:
        if getattr(exc, "status", None) != 404:
            return None
        return (
            f"this cluster serves no Experiment resource in API group {api_group()}. "
            "Install the CRDs generated for this group (tremor manifests), or, if the "
            "group was changed after installing, see 'Changing the API group' in "
            "docs/fork-guide.md"
        )
    return None


def run_forever(config: ToolConfig, namespace: str) -> int:
    """The process entrypoint: the live cluster, stopping on SIGTERM."""
    from tremor.cli import build_ledger_store
    from tremor.kube import IN_CLUSTER
    from tremor.run_resource import build_cluster_api, build_verdict_store

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    stopping = {"flag": False}

    def _on_term(signum: int, frame: object) -> None:
        stopping["flag"] = True

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    api, leases = build_cluster_api()
    problem = preflight(api, namespace)
    if problem is not None:
        log.error("%s", problem)
        return 2
    try:
        metrics, _ = start_metrics(config)
    except OSError as exc:
        log.error("cannot serve metrics: %s", exc)
        return 2
    try:
        start_verdicts(config, lambda: build_verdict_store(namespace))
    except (OSError, VerdictConfigError) as exc:
        log.error("cannot serve verdicts: %s", exc)
        return 2
    ledger = build_ledger_store(IN_CLUSTER, namespace) if metrics is not None else None
    serve(
        api,
        leases,
        namespace=namespace,
        config=config,
        holder=holder_name(),
        default_image=default_image_from_env(),
        should_stop=lambda: stopping["flag"],
        metrics=metrics,
        ledger=ledger,
    )
    return 0


def cmd_runner(args: Any) -> int:
    from tremor.apigroup import ApiGroupError, resolved_api_group
    from tremor.kube import pod_namespace
    from tremor.toolconfig import ToolConfigError, load_tool_config

    namespace = args.namespace or pod_namespace()
    if not namespace:
        print("tremor runner: no namespace; pass --namespace outside a pod")
        return 2
    try:
        config = load_tool_config()
        resolved = resolved_api_group()
    except (ToolConfigError, ApiGroupError) as exc:
        print(f"tremor runner: {exc}")
        return 2
    print(f"tremor runner: API group {resolved.group} (from {resolved.source})")
    return run_forever(config, namespace)


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "runner",
        help="run the in-cluster runner: schedule one Job per approved Experiment",
    )
    p.add_argument("--namespace", help="namespace of the resources (default: the pod's)")
    p.set_defaults(func=cmd_runner)
