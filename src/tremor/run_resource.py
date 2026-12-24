"""``tremor run-resource``: the entrypoint of a run Job.

The runner creates one Job per approval and records its name on the approval
before creating it. The Job checks everything again itself, because the runner
is only a scheduler: the approval must still exist, name this experiment, name
this Job, and match the Experiment's current spec hash. It must be signed by people on the
approvers list (see :mod:`tremor.signed_approval`), a change window must allow it now, the
kill switch must be off, its blast radius must be free, every configured sink must have its
credential, and every configured report store must accept a write. Only then does it inject.

A run that another tool asked for (``--request``) needs an approval for on-demand runs with
one left, and a request that is still wanted. The Job waits for a sign of life from whoever
asked before it injects, and stops and restores when they cancel or go silent (see
:mod:`tremor.run_request`).

With ``verdictEndpoint`` in the tool config it publishes its verdict as it runs, for the
runner to serve (see :mod:`tremor.verdict`).

After the run the ``sinks`` in the tool config get their event, as after ``tremor run``.
The pod's disk goes with the pod, so the full report is handed to the
stores under ``reports`` in the tool config (see :mod:`tremor.handoff`).

Outcome is written to the pod's termination message as one JSON line, which the
runner reads into the approval's status. Exit codes: 0 held, 1 not held (refuted,
aborted or inconclusive), 2 refused before anything was injected.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tremor.changewindow import refuse_now
from tremor.controller import JOB_DEADLINE_MARGIN_SECONDS, ClusterApi, runs_used
from tremor.engines.registry import EngineChoiceError
from tremor.handoff import (
    VOLUME_DIR,
    HandoffError,
    RunReport,
    build_stores,
    check_stores,
    hand_off,
)
from tremor.killswitch import ConfigMapSwitch, HaltFlag, KillSwitchError
from tremor.kube import IN_CLUSTER
from tremor.lease import LeaseApi, blast_radius_key, lease_name, release, try_acquire
from tremor.resources import ExperimentApproval, ResourceError, RunRequest, spec_hash
from tremor.run_request import REQUEST_TIMEOUT, RequestEnded, RequestWatch
from tremor.runner import RunStatus
from tremor.schema import Experiment, ExperimentLoadError, experiment_from_document
from tremor.signed_approval import ApprovalRefusedError, Proof, authenticate, names
from tremor.toolconfig import ToolConfig, ToolConfigError, load_tool_config
from tremor.verdict import VerdictFeed, VerdictStore, cluster_store

EXIT_HELD = 0
EXIT_NOT_HELD = 1
EXIT_REFUSED = 2
#: Kubelet keeps the termination message to 4096 bytes.
TERMINATION_LIMIT = 4096
DEFAULT_REPORT_DIR = "/tmp/tremor-reports"  # noqa: S108 (an emptyDir in the Job)
DEFAULT_TERMINATION_LOG = "/dev/termination-log"
#: What is kept of an outcome too long for the termination message.
_ESSENTIAL_KEYS = frozenset(
    {"verdict", "status", "runId", "restoreOk", "restoreSeconds", "abortCause", "reports"}
)


class Refused(Exception):
    """The run must not start. The message says why."""

    def __init__(self, message: str, refusal: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        #: Set when a change window refused the run; see tremor.changewindow.Refusal.
        self.refusal = refusal

    def outcome(self) -> dict[str, Any]:
        body: dict[str, Any] = {"refused": str(self)}
        if self.refusal is not None:
            body["refusal"] = self.refusal
        return body


def build_cluster_api() -> tuple[ClusterApi, LeaseApi]:
    """The live cluster, through the pod's service account."""
    from tremor.kube import api_client
    from tremor.lease import KubeLeaseApi

    client = api_client(IN_CLUSTER)
    return KubeClusterApi(client), KubeLeaseApi(client)


def build_verdict_store(namespace: str) -> VerdictStore:
    """Where run Jobs publish their verdict for the verdict endpoint."""
    return cluster_store(namespace)


class KubeClusterApi:
    """Experiments, approvals and run Jobs through the Kubernetes API."""

    def __init__(self, api_client: Any) -> None:
        from kubernetes import client

        from tremor.resources import VERSION, api_group

        self._custom: Any = client.CustomObjectsApi(api_client)
        self._batch: Any = client.BatchV1Api(api_client)
        self._core: Any = client.CoreV1Api(api_client)
        self._client = api_client
        self._group = api_group()
        self._version = VERSION

    @staticmethod
    def _status(exc: Exception) -> int | None:
        status = getattr(exc, "status", None)
        return status if isinstance(status, int) else None

    def read_halt(self, namespace: str) -> HaltFlag | None:
        return ConfigMapSwitch(self._core, namespace).read()

    def _list(self, plural: str, namespace: str) -> list[dict[str, Any]]:
        out = self._custom.list_namespaced_custom_object(
            self._group, self._version, namespace, plural
        )
        return [dict(item) for item in out.get("items", [])]

    def _get(self, plural: str, namespace: str, name: str, **options: Any) -> dict[str, Any] | None:
        try:
            obj = self._custom.get_namespaced_custom_object(
                self._group, self._version, namespace, plural, name, **options
            )
        except Exception as exc:
            if self._status(exc) == 404:
                return None
            raise
        return dict(obj)

    def _patch_status(self, plural: str, namespace: str, name: str, status: dict[str, Any]) -> None:
        self._custom.patch_namespaced_custom_object_status(
            self._group,
            self._version,
            namespace,
            plural,
            name,
            {"status": status},
            _content_type="application/merge-patch+json",
        )

    def get_experiment(self, namespace: str, name: str) -> dict[str, Any] | None:
        return self._get("experiments", namespace, name)

    def get_approval(self, namespace: str, name: str) -> dict[str, Any] | None:
        return self._get("experimentapprovals", namespace, name)

    def list_experiments(self, namespace: str) -> list[dict[str, Any]]:
        return self._list("experiments", namespace)

    def list_approvals(self, namespace: str) -> list[dict[str, Any]]:
        return self._list("experimentapprovals", namespace)

    def list_run_requests(self, namespace: str) -> list[dict[str, Any]]:
        try:
            return self._list("experimentrunrequests", namespace)
        except Exception as exc:
            if self._status(exc) == 404:
                # CRDs from before run requests: nobody can have made one.
                return []
            raise

    def get_run_request(self, namespace: str, name: str) -> dict[str, Any] | None:
        return self._get("experimentrunrequests", namespace, name, _request_timeout=REQUEST_TIMEOUT)

    def patch_run_request_status(self, namespace: str, name: str, status: dict[str, Any]) -> None:
        self._patch_status("experimentrunrequests", namespace, name, status)

    def delete_run_request(self, namespace: str, name: str, uid: str) -> None:
        self._custom.delete_namespaced_custom_object(
            self._group,
            self._version,
            namespace,
            "experimentrunrequests",
            name,
            # Not one made since under the same name.
            body={"preconditions": {"uid": uid}},
        )

    def list_jobs(self, namespace: str) -> list[dict[str, Any]]:
        from tremor.controller import MANAGED_BY

        selector = ",".join(f"{k}={v}" for k, v in MANAGED_BY.items())
        jobs = self._batch.list_namespaced_job(namespace, label_selector=selector)
        return [dict(self._client.sanitize_for_serialization(j)) for j in jobs.items]

    def create_job(self, namespace: str, body: dict[str, Any]) -> bool:
        try:
            self._batch.create_namespaced_job(namespace, body)
        except Exception as exc:
            if self._status(exc) == 409:
                return False
            raise
        return True

    def job_message(self, namespace: str, job_name: str) -> str | None:
        pods = self._core.list_namespaced_pod(namespace, label_selector=f"job-name={job_name}")
        for pod in pods.items:
            for cs in pod.status.container_statuses or []:
                terminated = cs.state.terminated if cs.state else None
                if terminated and terminated.message:
                    return str(terminated.message)
        return None

    def patch_experiment_status(self, namespace: str, name: str, status: dict[str, Any]) -> None:
        self._patch_status("experiments", namespace, name, status)

    def patch_approval_status(self, namespace: str, name: str, status: dict[str, Any]) -> None:
        self._patch_status("experimentapprovals", namespace, name, status)


def _write_termination(path: Path, summary: dict[str, Any]) -> None:
    text = json.dumps(summary, separators=(",", ":"))
    if len(text.encode("utf-8")) > TERMINATION_LIMIT:
        summary = {k: v for k, v in summary.items() if k in _ESSENTIAL_KEYS}
        text = json.dumps(summary, separators=(",", ":"))
    path.write_text(text + "\n", encoding="utf-8")


def _checked_request(
    cluster: ClusterApi,
    args: argparse.Namespace,
    approval: ExperimentApproval,
) -> RunRequest | None:
    """The run request this Job answers, if the approval is for those. Raises Refused."""
    limits = approval.spec.on_demand
    if limits is None:
        if args.request is not None:
            raise Refused(f"approval {args.approval!r} is not for on-demand runs")
        return None
    if args.request is None:
        raise Refused(f"approval {args.approval!r} is only for run requests, and this is none")
    obj = cluster.get_run_request(args.namespace, args.request)
    if obj is None:
        raise Refused(f"no ExperimentRunRequest named {args.request!r} in {args.namespace}")
    try:
        request = RunRequest.from_resource(obj)
    except ResourceError as exc:
        raise Refused(f"run request {args.request!r} is invalid: {exc}") from exc
    if request.spec.experiment != args.experiment:
        raise Refused(
            f"run request {args.request!r} asks for {request.spec.experiment!r}, "
            f"not {args.experiment!r}"
        )
    # Only the runner can write a status, so this is its word that the request was counted.
    recorded = approval.status.get("request") or {}
    if (recorded.get("name"), recorded.get("uid")) != (args.request, request.metadata.uid):
        raise Refused(f"Job {args.job_name} was not started for run request {args.request!r}")
    if not 1 <= runs_used(approval.status) <= limits.max_runs:
        raise Refused(
            f"approval {args.approval!r} has started more than the {limits.max_runs} runs it "
            "allows, or lost count"
        )
    return request


def _load_checked(
    cluster: ClusterApi, args: argparse.Namespace, config: ToolConfig
) -> tuple[Experiment, ExperimentApproval, list[Proof], str, RunRequest | None]:
    """Every check before injection, then what was checked, the Experiment's UID and the
    run request, if this run answers one.

    Raises Refused with the first check that fails.
    """
    try:
        flag = cluster.read_halt(args.namespace)
    except KillSwitchError as exc:
        raise Refused(f"the kill switch cannot be read: {exc}") from exc
    if flag is not None:
        raise Refused(f"the kill switch is on: {flag.describe()}")
    apr_obj = cluster.get_approval(args.namespace, args.approval)
    if apr_obj is None:
        raise Refused(f"no ExperimentApproval named {args.approval!r} in {args.namespace}")
    try:
        approval = ExperimentApproval.from_resource(apr_obj)
    except ResourceError as exc:
        raise Refused(f"approval {args.approval!r} is invalid: {exc}") from exc
    if approval.spec.experiment != args.experiment:
        raise Refused(
            f"approval {args.approval!r} approves {approval.spec.experiment!r}, "
            f"not {args.experiment!r}"
        )
    started_for = ((apr_obj.get("status") or {}).get("job")) or None
    if started_for != args.job_name:
        raise Refused(
            f"Job {args.job_name} was not started for this approval "
            f"(the runner recorded {started_for!r})"
        )
    exp_obj = cluster.get_experiment(args.namespace, args.experiment)
    if exp_obj is None:
        raise Refused(f"no Experiment named {args.experiment!r} in {args.namespace}")
    try:
        exp = experiment_from_document(exp_obj)
    except (ExperimentLoadError, ValueError) as exc:
        raise Refused(f"Experiment {args.experiment!r} is invalid: {exc}") from exc
    if spec_hash(args.experiment, exp_obj["spec"]) != approval.spec.spec_hash:
        raise Refused(f"Experiment {args.experiment!r} changed since it was approved")
    try:
        proofs = authenticate(
            approval,
            config.approvals,
            now=datetime.now(timezone.utc),
            standing=exp.schedule is not None,
        )
    except ApprovalRefusedError as exc:
        raise Refused(str(exc)) from exc
    window = refuse_now(config.change_windows, exp)
    if window is not None:
        raise Refused(window.message, window.to_status())
    request = _checked_request(cluster, args, approval)
    return exp, approval, proofs, str(exp_obj["metadata"].get("uid") or ""), request


def _watch_request(cluster: ClusterApi, namespace: str, request: RunRequest) -> RequestWatch:
    from tremor import cli

    return RequestWatch(
        lambda: cluster.get_run_request(namespace, request.metadata.name),
        uid=request.metadata.uid or "",
        window_seconds=request.spec.heartbeat_seconds,
        clock=cli._clock,
        sleep=cli._sleep,
    )


def _lease_seconds(exp: Experiment) -> int:
    return exp.duration_seconds + exp.restore.timeout_seconds + JOB_DEADLINE_MARGIN_SECONDS


def run(args: argparse.Namespace) -> int:
    from tremor import cli
    from tremor.lifecycle import LifecycleState

    termination = Path(args.termination_log)
    try:
        config = load_tool_config()
    except ToolConfigError as exc:
        _write_termination(termination, {"refused": f"tool config: {exc}"})
        return EXIT_REFUSED

    cluster, leases = build_cluster_api()
    try:
        exp, approval, proofs, uid, request = _load_checked(cluster, args, config)
    except Refused as exc:
        _write_termination(termination, exc.outcome())
        return EXIT_REFUSED

    # A minimal namespace of the options tremor run takes, for the shared run path.
    run_args = cli._parser().parse_args(
        ["run", "/dev/null", "--yes", "--report-dir", args.report_dir or DEFAULT_REPORT_DIR]
    )
    run_args.file = args.experiment
    run_args.context = IN_CLUSTER
    run_args.ledger_namespace = args.namespace
    asked = ""
    if request is not None:
        by = f" by {request.spec.requested_by}" if request.spec.requested_by else ""
        asked = f", run request {request.metadata.name}{by}"
    run_args.started_by = f"tremor-runner (approval {args.approval}{asked})"
    problem = cli.sink_problem(run_args, config)
    if problem is not None:
        _write_termination(termination, {"refused": f"{problem}; nothing was run"})
        return EXIT_REFUSED

    try:
        choice = cli.pick_engine(exp, config, in_cluster=True)
    except EngineChoiceError as exc:
        _write_termination(termination, {"refused": f"{exc}; nothing was run"})
        return EXIT_REFUSED

    stores = build_stores(config, volume_dir=VOLUME_DIR)
    try:
        check_stores(stores)
    except HandoffError as exc:
        _write_termination(
            termination, {"refused": f"the report could not be stored ({exc}); nothing was run"}
        )
        return EXIT_REFUSED

    watch: RequestWatch | None = None
    if request is not None:
        watch = _watch_request(cluster, args.namespace, request)
        try:
            watch.await_heartbeat()
        except RequestEnded as exc:
            _write_termination(termination, {"refused": f"{exc}; nothing was run"})
            return EXIT_REFUSED

    key = blast_radius_key(exp)
    lease = lease_name(key)
    taken = try_acquire(
        leases,
        args.namespace,
        lease,
        holder=args.job_name,
        duration_seconds=_lease_seconds(exp),
        now=datetime.now(timezone.utc),
    )
    if not taken.acquired:
        _write_termination(
            termination,
            {"refused": f"blast radius {key} is held by {taken.holder}; nothing was run"},
        )
        return EXIT_REFUSED

    lifecycle = LifecycleState.REVIEW
    try:
        feed = (
            VerdictFeed(build_verdict_store(args.namespace), exp, job=args.job_name, owner_uid=uid)
            if config.verdict_endpoint is not None
            else None
        )
        code, summary = cli.execute_run(
            run_args,
            exp,
            choice,
            tool_config=config,
            file_hash_value=approval.spec.spec_hash,
            approved_by=names(proofs),
            approval_signatures=proofs,
            lifecycle_before=lifecycle,
            # Before the sinks and the hand-off, so the outcome stands even if the pod
            # is killed during them.
            on_outcome=lambda outcome: _write_termination(termination, outcome),
            verdict_feed=feed,
            request=watch,
        )
    finally:
        release(leases, args.namespace, lease, holder=args.job_name)

    if summary is None:
        _write_termination(termination, {"refused": "tremor refused to start the run"})
        return EXIT_REFUSED
    if summary["status"] == RunStatus.REFUSED.value:
        # The window closed between the check above and this one.
        _write_termination(
            termination, {"refused": summary["error"], "refusal": summary["refusal"]}
        )
        return EXIT_REFUSED
    if stores:
        report = RunReport.from_dir(Path(str(summary["reportJson"])).parent)
        results = [r.to_json() for r in hand_off(stores, report)]
        print(json.dumps({"reports": results}))
        _write_termination(termination, {**summary, "reports": results})
    return EXIT_HELD if code == 0 else EXIT_NOT_HELD


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "run-resource",
        help="run one approved Experiment resource inside the cluster (used by run Jobs)",
    )
    p.add_argument("experiment", help="name of the Experiment resource")
    p.add_argument("--approval", required=True, help="name of the ExperimentApproval")
    p.add_argument("--job-name", required=True, help="name of this Job, as the runner recorded it")
    p.add_argument(
        "--request", help="name of the ExperimentRunRequest this run answers, if there is one"
    )
    p.add_argument("--namespace", required=True, help="namespace of the resources")
    p.add_argument(
        "--termination-log",
        default=DEFAULT_TERMINATION_LOG,
        help="where the JSON outcome is written (default: %(default)s)",
    )
    p.add_argument("--report-dir", default=None, help="where the report is written")
    p.set_defaults(func=run)
