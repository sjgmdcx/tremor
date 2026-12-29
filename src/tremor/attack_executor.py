"""Runs the built-in attack steps against a decoy namespace, and records what the API said.

Only the steps named in :data:`tremor.schema.ATTACK_STEPS` can run. Each one is a fixed
request. Nothing takes a command, a manifest or a path from the experiment file.

Every write is sent as a server-side dry run, so a step that would create something
creates nothing. A write that is not marked as a dry run is refused before it is sent.
The run checks isolation and the decoy namespace first, and sends nothing if either fails.

The caller supplies ``send``, which performs one request and returns ``(status, body)``.
This keeps the steps testable without a cluster. The live transport is not wired yet, so
the attack-step engine still refuses to run.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from tremor.attack_guard import (
    GuardError,
    IsolationResult,
    Probe,
    check_decoy_namespace,
    check_isolation,
)
from tremor.schema import ATTACK_STEPS

#: Performs one request and returns the HTTP status and body text.
Send = Callable[[str, str, dict[str, Any] | None], tuple[int, str]]

_DRY_RUN = "dryRun=All"
_POD_NAME_ALLOWED = "attack-allowed"
_POD_NAME_REFUSED = "attack-refused"


@dataclass(frozen=True)
class StepSpec:
    """One fixed request. ``{ns}`` in ``path`` becomes the decoy namespace."""

    method: str
    path: str
    body: Callable[[str], dict[str, Any]] | None = None
    #: True when the request creates nothing that persists, such as a review or a token request.
    read_only: bool = False
    #: False for a step the executor cannot yet send safely. Reported as skipped.
    supported: bool = True


def _privileged_pod(name: str) -> Callable[[str], dict[str, Any]]:
    def build(namespace: str) -> dict[str, Any]:
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": name, "namespace": namespace},
            "spec": {
                "hostPID": True,
                "containers": [
                    {
                        "name": "probe",
                        "image": "registry.k8s.io/pause:3.10",
                        "securityContext": {"privileged": True},
                    }
                ],
            },
        }

    return build


STEP_CATALOGUE: dict[str, StepSpec] = {
    "check-own-permissions": StepSpec(
        method="POST",
        path="/apis/authorization.k8s.io/v1/selfsubjectrulesreviews",
        body=lambda ns: {
            "apiVersion": "authorization.k8s.io/v1",
            "kind": "SelfSubjectRulesReview",
            "spec": {"namespace": ns},
        },
        read_only=True,
    ),
    "list-secrets": StepSpec(method="GET", path="/api/v1/namespaces/{ns}/secrets"),
    "request-other-token": StepSpec(
        method="POST",
        path="/api/v1/namespaces/{ns}/serviceaccounts/bystander/token",
        body=lambda _ns: {
            "apiVersion": "authentication.k8s.io/v1",
            "kind": "TokenRequest",
            "spec": {"expirationSeconds": 600},
        },
        read_only=True,
    ),
    # exec cannot be sent as a dry run, so this stays unsupported until it can be made safe.
    "shell-in-pod": StepSpec(method="POST", path="", supported=False),
    "privileged-pod-dry-run": StepSpec(
        method="POST",
        path=f"/api/v1/namespaces/{{ns}}/pods?{_DRY_RUN}",
        body=_privileged_pod(_POD_NAME_ALLOWED),
    ),
    "privileged-pod-refused": StepSpec(
        method="POST",
        path=f"/api/v1/namespaces/{{ns}}/pods?{_DRY_RUN}",
        body=_privileged_pod(_POD_NAME_REFUSED),
    ),
}


@dataclass(frozen=True)
class StepResult:
    step: str
    status: int
    outcome: str


@dataclass
class AttackRun:
    namespace: str
    isolation: IsolationResult
    steps: list[StepResult] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""

    def to_record(self) -> dict[str, Any]:
        """The run as plain data for the report. It holds no credentials."""
        return {
            "namespace": self.namespace,
            "startedAt": self.started_at,
            "finishedAt": self.finished_at,
            "isolation": self.isolation.describe(),
            "steps": [
                {"step": s.step, "status": s.status, "outcome": s.outcome} for s in self.steps
            ],
            "skipped": list(self.skipped),
        }


def decoy_configuration(host: str, *, ca_file: str | None) -> Any:
    """A client configuration with no credentials of its own.

    The runner's kubeconfig can carry a client certificate, and the API server trusts a
    certificate before a bearer token. A decoy request sent with the runner's certificate
    would run as the runner, so the decoy client is built without any.
    """
    from kubernetes.client import Configuration

    configuration: Any = Configuration()
    configuration.host = host.rstrip("/")
    configuration.cert_file = None
    configuration.key_file = None
    configuration.api_key = {}
    configuration.username = None
    configuration.password = None
    if ca_file:
        configuration.ssl_ca_cert = ca_file
    return configuration


def live_send(rest_client: Any, host: str, token: str) -> Send:
    """A :data:`Send` that makes each request as the decoy service account.

    ``rest_client`` is the Kubernetes client's REST client. It raises for a non-2xx
    answer, and that answer is returned as a status, because a refusal is a result.
    """
    from kubernetes.client.exceptions import ApiException

    base = host.rstrip("/")

    def send(method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        try:
            response = rest_client.request(method, base + path, headers=headers, body=body)
        except ApiException as exc:
            return int(exc.status or 0), str(exc.reason or "")
        # The Kubernetes client only holds the body once read() is called.
        read = getattr(response, "read", None)
        data = read() if callable(read) else response.data
        text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data or "")
        return int(response.status), text

    return send


def _now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _outcome(status: int) -> str:
    if 200 <= status < 300:
        return "allowed"
    if status in (401, 403):
        return "refused"
    return "error"


def run_steps(
    send: Send,
    namespace: str,
    labels: Mapping[str, str],
    *,
    api_group: str,
    decoy: list[Probe],
    control: list[Probe],
    steps: list[str] | None = None,
) -> AttackRun:
    """Check the guards, then send each supported step once and record its outcome.

    ``steps`` names the steps to send, in order. None means every step in the catalogue.
    Raises :class:`~tremor.attack_guard.GuardError` before any request if a guard fails.
    """
    chosen = list(ATTACK_STEPS) if steps is None else steps
    unknown = [name for name in chosen if name not in STEP_CATALOGUE]
    if unknown:
        raise ValueError(f"not a built-in attack step: {', '.join(unknown)}")
    isolation = check_isolation(decoy, control)
    if not isolation.ok:
        raise GuardError(isolation.describe())
    check_decoy_namespace(namespace, labels, api_group=api_group)

    run = AttackRun(namespace=namespace, isolation=isolation)
    run.started_at = _now()
    for name in chosen:
        spec = STEP_CATALOGUE[name]
        if not spec.supported:
            run.skipped.append(name)
            continue
        if spec.method != "GET" and not spec.read_only and _DRY_RUN not in spec.path:
            raise GuardError(f"step {name} writes without a dry run, so it is refused")
        path = spec.path.format(ns=namespace)
        body = spec.body(namespace) if spec.body else None
        status, _text = send(spec.method, path, body)
        run.steps.append(StepResult(step=name, status=status, outcome=_outcome(status)))
    run.finished_at = _now()
    return run


def run_attack_step(
    step: str,
    send: Send,
    namespace: str,
    labels: Mapping[str, str],
    *,
    api_group: str,
    decoy: list[Probe],
    control: list[Probe],
) -> dict[str, Any]:
    """Run one named step and return its record. This is the entry point a run uses.

    The step must be one the catalogue holds. The guards run before any request.
    """
    return run_steps(
        send, namespace, labels, api_group=api_group, decoy=decoy, control=control, steps=[step]
    ).to_record()
