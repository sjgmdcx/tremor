"""``tremor run-resource``: the entrypoint of a run Job.

The runner creates one Job per approval and records its name on the approval
before creating it. The Job checks everything again itself, because the runner
is only a scheduler: the approval must still exist, name this experiment, name
this Job, and match the Experiment's current spec hash. It must also be on the
approvers list and its blast radius must be free. Only then does it inject.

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

from tremor.controller import JOB_DEADLINE_MARGIN_SECONDS, ClusterApi
from tremor.kube import IN_CLUSTER
from tremor.lease import LeaseApi, blast_radius_key, lease_name, release, try_acquire
from tremor.resources import ExperimentApproval, ResourceError, spec_hash
from tremor.schema import Experiment, ExperimentLoadError, experiment_from_document
from tremor.toolconfig import ToolConfig, ToolConfigError, load_tool_config

EXIT_HELD = 0
EXIT_NOT_HELD = 1
EXIT_REFUSED = 2
#: Kubelet keeps the termination message to 4096 bytes.
TERMINATION_LIMIT = 4096
DEFAULT_REPORT_DIR = "/tmp/tremor-reports"  # noqa: S108 (an emptyDir in the Job)
DEFAULT_TERMINATION_LOG = "/dev/termination-log"


class Refused(Exception):
    """The run must not start. The message says why."""


def build_cluster_api() -> tuple[ClusterApi, LeaseApi]:
    """The live cluster, through the pod's service account."""
    from tremor.kube import api_client
    from tremor.lease import KubeLeaseApi

    client = api_client(IN_CLUSTER)
    return KubeClusterApi(client), KubeLeaseApi(client)  # type: ignore[return-value]


class KubeClusterApi:
    """Experiments and approvals through the custom objects API."""

    def __init__(self, api_client: Any) -> None:
        from kubernetes import client

        from tremor.resources import GROUP, VERSION

        self._api: Any = client.CustomObjectsApi(api_client)
        self._group = GROUP
        self._version = VERSION

    def _get(self, plural: str, namespace: str, name: str) -> dict[str, Any] | None:
        from kubernetes.client.exceptions import ApiException

        try:
            obj = self._api.get_namespaced_custom_object(
                self._group, self._version, namespace, plural, name
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        return dict(obj)

    def get_experiment(self, namespace: str, name: str) -> dict[str, Any] | None:
        return self._get("experiments", namespace, name)

    def get_approval(self, namespace: str, name: str) -> dict[str, Any] | None:
        return self._get("experimentapprovals", namespace, name)


def _write_termination(path: Path, summary: dict[str, Any]) -> None:
    text = json.dumps(summary, separators=(",", ":"))
    if len(text.encode("utf-8")) > TERMINATION_LIMIT:
        summary = {k: v for k, v in summary.items() if k in {"verdict", "status", "runId"}}
        text = json.dumps(summary, separators=(",", ":"))
    path.write_text(text + "\n", encoding="utf-8")


def _load_checked(
    cluster: ClusterApi, args: argparse.Namespace, config: ToolConfig
) -> tuple[dict[str, Any], Experiment, ExperimentApproval]:
    """Every check before injection. Raises Refused with the first one that fails."""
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
    if not config.approvals.allows(approval.spec.approved_by):
        raise Refused(
            f"{approval.spec.approved_by!r} is not in approvals.approvers in the tool config"
        )
    return exp_obj, exp, approval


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
        _, exp, approval = _load_checked(cluster, args, config)
    except Refused as exc:
        _write_termination(termination, {"refused": str(exc)})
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

    # A minimal namespace of the options tremor run takes, for the shared run path.
    run_args = cli._parser().parse_args(
        ["run", "/dev/null", "--yes", "--report-dir", args.report_dir or DEFAULT_REPORT_DIR]
    )
    run_args.file = args.experiment
    run_args.context = IN_CLUSTER
    run_args.engine = config.runner.engine
    run_args.ledger_namespace = args.namespace
    run_args.started_by = f"tremor-runner (approval {args.approval})"
    lifecycle = LifecycleState.REVIEW
    try:
        code, summary = cli.execute_run(
            run_args,
            exp,
            tool_config=config,
            file_hash_value=approval.spec.spec_hash,
            approved_by=approval.spec.approved_by,
            lifecycle_before=lifecycle,
        )
    finally:
        release(leases, args.namespace, lease, holder=args.job_name)

    if summary is None:
        _write_termination(termination, {"refused": "tremor refused to start the run"})
        return EXIT_REFUSED
    _write_termination(termination, summary)
    return EXIT_HELD if code == 0 else EXIT_NOT_HELD


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "run-resource",
        help="run one approved Experiment resource inside the cluster (used by run Jobs)",
    )
    p.add_argument("experiment", help="name of the Experiment resource")
    p.add_argument("--approval", required=True, help="name of the ExperimentApproval")
    p.add_argument("--job-name", required=True, help="name of this Job, as the runner recorded it")
    p.add_argument("--namespace", required=True, help="namespace of the resources")
    p.add_argument(
        "--termination-log",
        default=DEFAULT_TERMINATION_LOG,
        help="where the JSON outcome is written (default: %(default)s)",
    )
    p.add_argument("--report-dir", default=None, help="where the report is written")
    p.set_defaults(func=run)
