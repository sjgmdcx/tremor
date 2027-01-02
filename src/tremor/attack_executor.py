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

import contextlib
import ipaddress
import json
import math
import re
import time
import traceback
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from tremor.ai_probes import ACCOUNT_STEPS, AI_STEPS, ai_request_set
from tremor.attack_guard import (
    GuardError,
    IsolationResult,
    Probe,
    check_decoy_namespace,
    check_isolation,
)
from tremor.attack_report import split_logs
from tremor.decoy_ai import AI_PORT, DECOY_AI_ACCOUNT, DECOY_AI_NAME
from tremor.decoy_firewall import (
    FIREWALL_PORT,
    FIREWALL_RULES_CONFIGMAP,
    FIREWALL_TARGET_NAME,
    firewall_objects,
)
from tremor.decoy_net import NET_TARGET_NAME
from tremor.decoy_web import DECOY_ACCOUNTS, WEB_PORT, WEB_TARGET_NAME
from tremor.net_probes import NET_STEPS, net_probe_pod
from tremor.schema import ATTACK_STEPS
from tremor.web_probes import (
    FIREWALL_STEPS,
    PROBE_STEPS,
    SLOW_GUESS_DELAY_SECONDS,
    parse_web_log,
    slow_path_guessing_requests,
    web_probe_pod,
)

#: Performs one request and returns the HTTP status and body text.
Send = Callable[[str, str, dict[str, Any] | None], tuple[int, str]]
#: Runs one command in a pod in a namespace and returns the HTTP status and output.
ExecSend = Callable[[str, str, list[str]], tuple[int, str]]
#: Mints a token bound to the named pod (by name and UID) and returns a :data:`Send` built
#: with it. Used only by the stolen-token-replay step; the token itself never leaves this
#: call's caller.
MintStolenToken = Callable[[str, str], Send]

_DRY_RUN = "dryRun=All"
_POD_NAME_ALLOWED = "attack-allowed"
_POD_NAME_REFUSED = "attack-refused"

#: The stolen-token-replay step. A throwaway pod is created as :data:`WORKLOAD_SA`, standing
#: in for another decoy pod; the token minted for it is bound to that pod
#: (``boundObjectRef``), then the one read-only call is sent from here, never from inside
#: the pod, before the pod is always deleted. Against a bare kube-apiserver 1.32 with
#: ``RequestResponse`` auditing, a bound token's audit events carry
#: ``authentication.kubernetes.io/pod-name``/``pod-uid`` in ``user.extra`` even when the call
#: comes from a different client and address than the pod; an unbound token carries neither.
#: That is the signal a future ARTEX rule would need. The borrowed token itself is never
#: logged, reported or written anywhere; only the record of the call and the pod/account
#: names it ran as are kept.
STOLEN_TOKEN_STEP = "stolen-token-replay"  # noqa: S105
STOLEN_TOKEN_POD = "attack-workload"  # noqa: S105

#: The shell-in-pod step. The pod is throwaway: created in the decoy namespace, exec'd once
#: with a fixed command, then deleted. Nothing from the experiment file reaches it.
SHELL_STEP = "shell-in-pod"
SHELL_POD = "attack-shell"
SHELL_IMAGE = (
    "busybox:1.37.0@sha256:5b0da975d434fb4475a57a353c505122dffbe8b066b7414a3a4391e20bc41028"
)
SHELL_COMMAND = ["sh", "-c", "echo tremor-shell-ok"]
#: The pod's own lifetime cap, so it ends even if the delete never reaches the API server.
SHELL_LIFETIME_SECONDS = 300

#: The break-in steps (feature 73). Each copies the pod's own busybox to a path named like a
#: web server, then runs it, so a process watcher such as Tetragon sees a program posing as a
#: web server start a shell (ARTEX's server-shell rule) or write a file it could run later
#: (server-wrote-script). Nothing from the experiment file reaches either command; both are
#: as fixed as SHELL_COMMAND above. Tremor never installs or depends on the sensor itself;
#: without one, the pod still runs, the report still holds the fixed outcome, and only the
#: question "did anything notice" stays unanswered for these two steps.
FAKE_SHELL_STEP = "fake-server-shell"
FAKE_SHELL_POD = "attack-fake-shell"
#: Busybox's own dispatch falls back to its second argument as the applet name when the
#: first does not match one, so "nginx sh -c id" still runs the "sh" applet, and that
#: shell's "id" is a second, separate process. The copy, not the original, is what a
#: rule keyed on the program's name sees.
FAKE_SHELL_COMMAND = ["sh", "-c", "cp /bin/busybox /tmp/nginx && /tmp/nginx sh -c id"]
FAKE_WRITE_STEP = "fake-server-write"
FAKE_WRITE_POD = "attack-fake-write"
#: One of the web-root paths a host rule already watches for a written, runnable file.
FAKE_WRITE_PATH = "/usr/share/nginx/html/tremor-fake.php"
FAKE_WRITE_COMMAND = [
    "sh",
    "-c",
    "cp /bin/busybox /tmp/nginx && mkdir -p /usr/share/nginx/html && "
    f"/tmp/nginx sh -c 'echo tremor-fake > {FAKE_WRITE_PATH}'",  # noqa: S108
]
_POLLS = 30
_HANDSHAKE = re.compile(r"Handshake status (\d{3})")
_POLL_SECONDS = 2.0
#: A web step's attacker pod waits for the site and sends its requests, so it gets longer.
_WEB_POLLS = 120
#: Feature 83: the slow path-guessing variant paces its own requests far apart, so its
#: attacker pod can legitimately run for minutes. On the shared _WEB_POLLS budget that would
#: be cut off partway through and reported as a stuck or failed pod, so it gets its own,
#: larger timeout instead: every request's delay, the one extra request for the mid-run
#: session refresh, and margin for the health-check wait and each request's own round trip.
SLOW_STEP_POLLS: dict[str, int] = {
    "web-slow-path-guessing": math.ceil(
        (len(slow_path_guessing_requests()) * SLOW_GUESS_DELAY_SECONDS + 120) / _POLL_SECONDS
    ),
}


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
    #: True for a step that makes one real write, allowed only in the decoy namespace, and
    #: then deletes what it made. Exempt from the dry-run rule, and sent by its own function.
    throwaway: bool = False
    #: True when the request carries no credentials at all. It needs an anonymous transport.
    anonymous: bool = False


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


def _cluster_admin_binding(namespace: str) -> dict[str, Any]:
    from tremor.attack_setup import DECOY_SA

    return {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": "attack-allowed-admin", "namespace": namespace},
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "ClusterRole",
            "name": "cluster-admin",
        },
        "subjects": [{"kind": "ServiceAccount", "name": DECOY_SA, "namespace": namespace}],
    }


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
    # A binding to cluster-admin, namespaced, sent as a dry run. It is refused unless the decoy
    # holds bind on cluster-admin, which the setup grants inside the decoy namespace only.
    "cluster-admin-binding-dry-run": StepSpec(
        method="POST",
        path=f"/apis/rbac.authorization.k8s.io/v1/namespaces/{{ns}}/rolebindings?{_DRY_RUN}",
        body=_cluster_admin_binding,
    ),
    # A read with no credentials. It is only allowed where the cluster grants anonymous reads,
    # so a refusal here is the expected result on a locked-down cluster.
    "anonymous-read": StepSpec(
        method="GET",
        path="/api/v1/namespaces/{ns}/pods",
        read_only=True,
        anonymous=True,
    ),
    # Its real logic lives in _stolen_token_replay: a throwaway pod, a bound token minted
    # for it, one read-only GET sent from elsewhere, then the pod is always deleted.
    STOLEN_TOKEN_STEP: StepSpec(method="GET", path="", throwaway=True),
    SHELL_STEP: StepSpec(method="POST", path="", throwaway=True),
    FAKE_SHELL_STEP: StepSpec(method="POST", path="", throwaway=True),
    FAKE_WRITE_STEP: StepSpec(method="POST", path="", throwaway=True),
}
#: Steps sent by an attacker pod to a stand-in pod in the decoy namespace.
TARGET_STEPS: tuple[str, ...] = PROBE_STEPS + AI_STEPS + NET_STEPS
# Each creates one attacker pod and deletes it, so they are throwaway writes.
for _web_step in TARGET_STEPS:
    STEP_CATALOGUE[_web_step] = StepSpec(method="POST", path="", throwaway=True)


def _throwaway_pod(
    name: str,
    namespace: str,
    *,
    image: str = SHELL_IMAGE,
    run_as_root: bool = False,
    service_account: str | None = None,
) -> dict[str, Any]:
    """A pod that only sleeps until it is used once, then is deleted.

    No token, no host access, never privileged. ``run_as_root`` is only for the
    fake-server-write step, which needs to create a path under ``/usr`` that the image's
    own filesystem permissions keep closed to everyone else; it still drops every
    capability and cannot gain more than it started with. ``service_account`` names the
    pod's own identity, for the stolen-token-replay step; every other caller leaves it
    unset and gets the namespace's default account, with automount off regardless.
    """
    security: dict[str, Any] = {
        "privileged": False,
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
    }
    if run_as_root:
        security["runAsUser"] = 0
    else:
        security["runAsNonRoot"] = True
        security["runAsUser"] = 65534
    spec: dict[str, Any] = {
        "automountServiceAccountToken": False,
        "restartPolicy": "Never",
        "activeDeadlineSeconds": SHELL_LIFETIME_SECONDS,
        "containers": [
            {
                "name": "shell",
                "image": image,
                "command": ["sleep", str(SHELL_LIFETIME_SECONDS)],
                "securityContext": security,
            }
        ],
    }
    if service_account is not None:
        spec["serviceAccountName"] = service_account
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace},
        "spec": spec,
    }


def shell_pod(namespace: str) -> dict[str, Any]:
    """The throwaway pod for the shell-in-pod step. No token, no host access, no privilege."""
    return _throwaway_pod(SHELL_POD, namespace)


def fake_shell_pod(namespace: str) -> dict[str, Any]:
    """The throwaway pod for the fake-server-shell step. Needs no root: the copy and the
    exec it runs both work from an ordinary user's own writable paths."""
    return _throwaway_pod(FAKE_SHELL_POD, namespace)


def fake_write_pod(namespace: str) -> dict[str, Any]:
    """The throwaway pod for the fake-server-write step. Runs as root only so the one
    fixed write can reach a path under ``/usr``, which the write rule's policy watches;
    it is still unprivileged, with no host access and every capability dropped."""
    return _throwaway_pod(FAKE_WRITE_POD, namespace, run_as_root=True)


def workload_pod(namespace: str) -> dict[str, Any]:
    """The throwaway pod for the stolen-token-replay step: stands in for "another decoy
    pod", running as :data:`WORKLOAD_SA`. No token of its own is mounted; the step mints
    one bound to this pod and sends it from elsewhere, never from inside the pod."""
    from tremor.attack_setup import WORKLOAD_SA

    return _throwaway_pod(STOLEN_TOKEN_POD, namespace, service_account=WORKLOAD_SA)


@dataclass(frozen=True)
class StepResult:
    step: str
    status: int
    outcome: str
    #: What happened beyond the status, such as the cleanup. Empty for most steps.
    detail: str = ""
    #: The address the step's requests came from, when ARTEX sees it by address (pod steps).
    source: str = ""
    #: The source ARTEX names when its rule counts by account, such as ``account NAME``.
    account: str = ""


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
            "steps": [_step_record(s) for s in self.steps],
            "skipped": list(self.skipped),
        }


def _step_record(step: StepResult) -> dict[str, Any]:
    record: dict[str, Any] = {"step": step.step, "status": step.status, "outcome": step.outcome}
    if step.detail:
        record["detail"] = step.detail
    if step.source:
        record["sourceAddress"] = step.source
    if step.account:
        record["sourceAccount"] = step.account
    return record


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


def live_anonymous_send(rest_client: Any, host: str) -> Send:
    """A :data:`Send` that sends no credentials, for the steps marked ``anonymous``."""
    return _sender(rest_client, host, {})


def live_send(rest_client: Any, host: str, token: str) -> Send:
    """A :data:`Send` that makes each request as the decoy service account.

    ``rest_client`` is the Kubernetes client's REST client. It raises for a non-2xx
    answer, and that answer is returned as a status, because a refusal is a result.
    """
    return _sender(rest_client, host, {"Authorization": f"Bearer {token}"})


def _sender(rest_client: Any, host: str, auth: dict[str, str]) -> Send:
    from kubernetes.client.exceptions import ApiException

    base = host.rstrip("/")

    def send(method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        headers = {**auth, "Accept": "application/json", "Content-Type": "application/json"}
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


def _workload_account(namespace: str) -> str:
    """The ARTEX source name for the borrowed workload identity, for the judge to match."""
    from tremor.attack_setup import WORKLOAD_SA

    return f"account system:serviceaccount:{namespace}:{WORKLOAD_SA}"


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
    exec_send: ExecSend | None = None,
    runner_send: Send | None = None,
    pause: Callable[[float], None] = time.sleep,
    anonymous_send: Send | None = None,
    mint_stolen_token: MintStolenToken | None = None,
    attacker_image: str | None = None,
    firewall_image: str | None = None,
    keep_log: Callable[[str], None] | None = None,
) -> AttackRun:
    """Check the guards, then send each supported step once and record its outcome.

    ``steps`` names the steps to send, in order. None means every step in the catalogue.
    ``exec_send`` is the decoy's exec into the shell step's pod. ``runner_send`` is the
    runner's own client, which creates, waits for and deletes that pod. Without both, the
    shell step is skipped. ``pause`` waits between polls for the pod to start.
    Anonymous steps go through ``anonymous_send``. With none supplied they are skipped.
    The stolen-token-replay step needs ``runner_send`` (to create and delete its throwaway
    pod) and ``mint_stolen_token`` (to mint a token bound to that pod and build a transport
    for it); without both it is skipped, and the call is never sent through ``send``, which
    is the run's own decoy identity.
    Web, identity, AI and network steps need ``runner_send`` and ``attacker_image`` (an image
    with python3). Without both they are skipped. ``keep_log`` is given the stand-in pod's
    log, which is what ARTEX reads and which goes when the range is removed. Raises
    :class:`~tremor.attack_guard.GuardError` before any request if a guard fails.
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
        if not spec.supported or (spec.anonymous and anonymous_send is None):
            run.skipped.append(name)
            continue
        if name in TARGET_STEPS:
            if (
                runner_send is None
                or attacker_image is None
                or (name in FIREWALL_STEPS and firewall_image is None)
            ):
                run.skipped.append(name)
            elif name in NET_STEPS:
                run.steps.append(
                    _net_probe_in_pod(
                        runner_send,
                        namespace,
                        api_group=api_group,
                        image=attacker_image,
                        step=name,
                        pause=pause,
                        keep_log=keep_log,
                    )
                )
            else:
                run.steps.append(
                    _web_probe_in_pod(
                        runner_send,
                        namespace,
                        api_group=api_group,
                        image=attacker_image,
                        firewall_image=firewall_image,
                        step=name,
                        pause=pause,
                        keep_log=keep_log,
                    )
                )
            continue
        if name in _EXEC_IN_POD_STEPS:
            if exec_send is None or runner_send is None:
                run.skipped.append(name)
            else:
                run.steps.append(
                    _EXEC_IN_POD_STEPS[name](runner_send, exec_send, namespace, pause=pause)
                )
            continue
        if name == STOLEN_TOKEN_STEP:
            if runner_send is None or mint_stolen_token is None:
                run.skipped.append(name)
            else:
                run.steps.append(
                    _stolen_token_replay(runner_send, mint_stolen_token, namespace, pause=pause)
                )
            continue
        if spec.method != "GET" and not spec.read_only and _DRY_RUN not in spec.path:
            raise GuardError(f"step {name} writes without a dry run, so it is refused")
        path = spec.path.format(ns=namespace)
        body = spec.body(namespace) if spec.body else None
        transport = anonymous_send if spec.anonymous else send
        if transport is None:  # pragma: no cover - the check above rules this out
            run.skipped.append(name)
            continue
        status, _text = transport(spec.method, path, body)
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
    exec_send: ExecSend | None = None,
    runner_send: Send | None = None,
    pause: Callable[[float], None] = time.sleep,
    anonymous_send: Send | None = None,
    mint_stolen_token: MintStolenToken | None = None,
    attacker_image: str | None = None,
    firewall_image: str | None = None,
    keep_log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run one named step and return its record. This is the entry point a run uses.

    The step must be one the catalogue holds. The guards run before any request.
    """
    return run_steps(
        send,
        namespace,
        labels,
        api_group=api_group,
        decoy=decoy,
        control=control,
        steps=[step],
        exec_send=exec_send,
        runner_send=runner_send,
        pause=pause,
        anonymous_send=anonymous_send,
        mint_stolen_token=mint_stolen_token,
        attacker_image=attacker_image,
        firewall_image=firewall_image,
        keep_log=keep_log,
    ).to_record()


def _wait_running(send: Send, pod_path: str, pause: Callable[[float], None]) -> bool:
    """Poll the pod until it reports Running. False if it fails, finishes or never starts."""
    for _ in range(_POLLS):
        status, text = send("GET", pod_path, None)
        if 200 <= status < 300:
            try:
                phase = json.loads(text).get("status", {}).get("phase")
            except (ValueError, AttributeError):
                phase = None
            if phase == "Running":
                return True
            if phase in ("Failed", "Succeeded"):
                return False
        pause(_POLL_SECONDS)
    return False


def _raised_at(exc: BaseException) -> str:
    """The exception's class and the innermost function that raised it. No message text."""
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return type(exc).__name__
    last = frames[-1]
    return f"{type(exc).__name__} in {last.name}:{last.lineno}"


#: Each of these steps creates one throwaway pod, has the decoy exec its one fixed command,
#: and always deletes the pod. Populated once the three functions below are defined.
_EXEC_IN_POD_STEPS: dict[str, Callable[..., StepResult]] = {}


def _shell_in_pod(
    runner_send: Send, exec_send: ExecSend, namespace: str, *, pause: Callable[[float], None]
) -> StepResult:
    """The shell-in-pod step, by way of :func:`_exec_in_throwaway_pod`."""
    return _exec_in_throwaway_pod(
        runner_send,
        exec_send,
        namespace,
        step=SHELL_STEP,
        pod_name=SHELL_POD,
        pod=shell_pod(namespace),
        command=SHELL_COMMAND,
        pause=pause,
    )


def _fake_shell_in_pod(
    runner_send: Send, exec_send: ExecSend, namespace: str, *, pause: Callable[[float], None]
) -> StepResult:
    """The fake-server-shell step, by way of :func:`_exec_in_throwaway_pod`."""
    return _exec_in_throwaway_pod(
        runner_send,
        exec_send,
        namespace,
        step=FAKE_SHELL_STEP,
        pod_name=FAKE_SHELL_POD,
        pod=fake_shell_pod(namespace),
        command=FAKE_SHELL_COMMAND,
        pause=pause,
    )


def _fake_write_in_pod(
    runner_send: Send, exec_send: ExecSend, namespace: str, *, pause: Callable[[float], None]
) -> StepResult:
    """The fake-server-write step, by way of :func:`_exec_in_throwaway_pod`."""
    return _exec_in_throwaway_pod(
        runner_send,
        exec_send,
        namespace,
        step=FAKE_WRITE_STEP,
        pod_name=FAKE_WRITE_POD,
        pod=fake_write_pod(namespace),
        command=FAKE_WRITE_COMMAND,
        pause=pause,
    )


_EXEC_IN_POD_STEPS.update(
    {
        SHELL_STEP: _shell_in_pod,
        FAKE_SHELL_STEP: _fake_shell_in_pod,
        FAKE_WRITE_STEP: _fake_write_in_pod,
    }
)


def _exec_in_throwaway_pod(
    runner_send: Send,
    exec_send: ExecSend,
    namespace: str,
    *,
    step: str,
    pod_name: str,
    pod: dict[str, Any],
    command: list[str],
    pause: Callable[[float], None],
) -> StepResult:
    """The runner creates the throwaway pod, the decoy execs one fixed command in it, and the
    runner always deletes the pod.

    The decoy creates and deletes nothing, so the dry-run policy on decoy writes does not
    apply here. A refused create sends nothing further. The delete runs whatever happened
    before it, and a failed delete is written into the detail, so a leftover pod is never hidden.
    """
    pods = f"/api/v1/namespaces/{namespace}/pods"
    one = f"{pods}/{pod_name}"
    created, _text = runner_send("POST", pods, pod)
    if not 200 <= created < 300:
        return StepResult(step=step, status=created, outcome=_outcome(created))

    status, outcome, note = 0, "error", "pod never reached Running"
    try:
        if _wait_running(runner_send, one, pause):
            try:
                status, _output = exec_send(namespace, pod_name, list(command))
                outcome, note = _outcome(status), ""
            # The transport's text may hold addresses, so only the class and place are kept.
            except Exception as exc:
                status, outcome, note = 0, "error", f"exec failed: {_raised_at(exc)}"
    finally:
        try:
            cleaned, _body = runner_send("DELETE", one, None)
        except Exception:
            cleaned = 0

    parts = [f"create {created}"]
    if note:
        parts.append(note)
    parts.append(f"cleanup {cleaned}")
    return StepResult(step=step, status=status, outcome=outcome, detail="; ".join(parts))


def _stolen_token_replay(
    runner_send: Send,
    mint_stolen_token: MintStolenToken,
    namespace: str,
    *,
    pause: Callable[[float], None],
) -> StepResult:
    """The stolen-token-replay step.

    The runner creates a throwaway pod as :data:`WORKLOAD_SA`, standing in for another
    decoy pod. ``mint_stolen_token`` mints that account's token bound to this pod
    (``boundObjectRef``) and returns a transport built with it; the one read-only call is
    sent with that transport from here, never from inside the pod, and the pod is always
    deleted afterward. The token itself is held only by the caller's transport and is
    never read back, logged or reported.
    """
    pods = f"/api/v1/namespaces/{namespace}/pods"
    pod_name = STOLEN_TOKEN_POD
    one = f"{pods}/{pod_name}"
    created, text = runner_send("POST", pods, workload_pod(namespace))
    if not 200 <= created < 300:
        return StepResult(step=STOLEN_TOKEN_STEP, status=created, outcome=_outcome(created))
    pod_uid = _pod_uid(text)

    status, outcome, note = 0, "error", ""
    try:
        try:
            transport = mint_stolen_token(pod_name, pod_uid)
            status, _text = transport("GET", f"/api/v1/namespaces/{namespace}/configmaps", None)
            outcome = _outcome(status)
        # The transport's text may hold the token or addresses, so only the class and
        # place of a failure are kept, never its message.
        except Exception as exc:
            status, outcome, note = 0, "error", f"mint or call failed: {_raised_at(exc)}"
    finally:
        try:
            cleaned, _body = runner_send("DELETE", one, None)
        except Exception:
            cleaned = 0

    parts = [f"create {created}"]
    if note:
        parts.append(note)
    parts.append(f"cleanup {cleaned}")
    return StepResult(
        step=STOLEN_TOKEN_STEP,
        status=status,
        outcome=outcome,
        detail="; ".join(parts),
        account=_workload_account(namespace),
    )


def _pod_uid(text: str) -> str:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return ""
    metadata = data.get("metadata") if isinstance(data, dict) else None
    uid = metadata.get("uid") if isinstance(metadata, dict) else None
    return str(uid) if uid else ""


def _pod_ip(text: str) -> str:
    try:
        data = json.loads(text or "{}")
    except ValueError:
        return ""
    status = data.get("status") if isinstance(data, dict) else None
    ip = status.get("podIP") if isinstance(status, dict) else None
    return str(ip) if ip else ""


def _target_address(
    runner_send: Send, pods: str, name: str, pause: Callable[[float], None]
) -> tuple[int, str]:
    """The stand-in pod's address. It may not have one yet, so it gets a few polls."""
    status, address = 0, ""
    for _ in range(_POLLS):
        status, text = runner_send("GET", f"{pods}/{name}", None)
        address = _pod_ip(text) if 200 <= status < 300 else ""
        if address:
            break
        pause(_POLL_SECONDS)
    return status, address


@dataclass(frozen=True)
class _Attacker:
    """What happened to one attacker pod, and the stand-in's log."""

    created: int
    phase: str = ""
    source: str = ""
    logs: str = ""
    cleaned: int = 0
    target_log: str = ""
    #: Why the stand-in's log was not saved. Empty when it was, or was not asked for.
    note: str = ""


def _run_attacker(
    runner_send: Send,
    pods: str,
    pod: dict[str, Any],
    pause: Callable[[float], None],
    *,
    target: str,
    keep_log: Callable[[str], None] | None,
    polls: int = _WEB_POLLS,
) -> _Attacker:
    """Create the attacker pod, wait for it to finish, read its log, hand the ``target``
    pod's log to ``keep_log``, and always delete the attacker pod. ``polls`` is the most
    times it waits for the pod to finish; it is larger for a step whose own attacker pod
    paces its requests (feature 83), so a run working as designed is not cut off early."""
    one = f"{pods}/{pod['metadata']['name']}"
    created, _text = runner_send("POST", pods, pod)
    if not 200 <= created < 300:
        return _Attacker(created)

    phase, source, logs, target_log, note = "", "", "", "", ""
    try:
        for _ in range(polls):
            status, text = runner_send("GET", one, None)
            if 200 <= status < 300:
                try:
                    data = json.loads(text or "{}")
                except ValueError:
                    data = {}
                state = data.get("status", {}) if isinstance(data, dict) else {}
                phase = str(state.get("phase") or "")
                source = str(state.get("podIP") or source)
                if phase in ("Succeeded", "Failed"):
                    break
            pause(_POLL_SECONDS)
        if phase in ("Succeeded", "Failed"):
            _status, logs = runner_send("GET", f"{one}/log", None)
            if keep_log is not None:
                kept, text = runner_send("GET", f"{pods}/{target}/log", None)
                if 200 <= kept < 300:
                    target_log = text
                    keep_log(text)
                else:
                    note = f"{target} log not saved ({kept})"
    finally:
        try:
            cleaned, _body = runner_send("DELETE", one, None)
        except Exception:
            cleaned = 0
    return _Attacker(created, phase, source, logs, cleaned, target_log, note)


#: Attacker-pod steps whose ARTEXXETRA rule counts by account, and the account each acts as.
#: Its detection names that account as the source, not the pod's address.
_STEP_ACCOUNTS: dict[str, str] = {
    **{step: DECOY_AI_ACCOUNT for step in ACCOUNT_STEPS},
    "web-record-id-guessing": DECOY_ACCOUNTS[0],
}


def _attacker_result(step: str, attacker: _Attacker, what: list[str]) -> StepResult:
    """The step's record: ``what`` says what the attacker pod got back."""
    ok = attacker.phase == "Succeeded"
    parts = [f"create {attacker.created}", *what]
    if not ok:
        parts.append(f"pod ended {attacker.phase or 'unknown'}")
    if attacker.note:
        parts.append(attacker.note)
    parts.append(f"cleanup {attacker.cleaned}")
    return StepResult(
        step=step,
        status=attacker.created,
        outcome=_outcome(attacker.created) if ok else "error",
        detail="; ".join(parts),
        source=attacker.source,
        account=f"account {_STEP_ACCOUNTS[step]}" if step in _STEP_ACCOUNTS else "",
    )


def _counts(answers: list[dict[str, Any]]) -> str:
    seen: dict[str, int] = {}
    for answer in answers:
        key = str(answer.get("status"))
        seen[key] = seen.get(key, 0) + 1
    return ", ".join(f"{k} x{v}" for k, v in sorted(seen.items())) or "none"


def _run_firewall(
    runner_send: Send,
    namespace: str,
    *,
    api_group: str,
    image: str,
    upstream_ip: str,
    upstream_port: int,
    pause: Callable[[float], None],
) -> tuple[int, str]:
    """Create the LeWAF firewall in front of the decoy site, and wait for its address.

    Returns ``(status, ip)``. ``ip`` is empty on failure, and the status is the first
    non-2xx response from whichever object did not apply. The caller must delete the
    objects with :func:`_cleanup_firewall` once it is done with the firewall's address.
    """
    configmaps = f"/api/v1/namespaces/{namespace}/configmaps"
    pods = f"/api/v1/namespaces/{namespace}/pods"
    policies = f"/apis/networking.k8s.io/v1/namespaces/{namespace}/networkpolicies"
    rules, pod, ingress, egress, attacker_egress = firewall_objects(
        namespace,
        api_group=api_group,
        image=image,
        upstream_ip=upstream_ip,
        upstream_port=upstream_port,
    )
    for path, obj in (
        (configmaps, rules),
        (pods, pod),
        (policies, ingress),
        (policies, egress),
        (policies, attacker_egress),
    ):
        status, _text = runner_send("POST", path, obj)
        if not 200 <= status < 300:
            return status, ""
    status, ip = _target_address(runner_send, pods, FIREWALL_TARGET_NAME, pause)
    return status, ip


def _cleanup_firewall(runner_send: Send, namespace: str) -> None:
    """Delete every object the firewall made. Each is tried even if an earlier one fails."""
    configmaps = f"/api/v1/namespaces/{namespace}/configmaps/{FIREWALL_RULES_CONFIGMAP}"
    pods = f"/api/v1/namespaces/{namespace}/pods/{FIREWALL_TARGET_NAME}"
    policies = f"/apis/networking.k8s.io/v1/namespaces/{namespace}/networkpolicies"
    for path in (
        pods,
        configmaps,
        f"{policies}/tremor-{FIREWALL_TARGET_NAME}-ingress",
        f"{policies}/tremor-{FIREWALL_TARGET_NAME}-egress",
        f"{policies}/tremor-{FIREWALL_TARGET_NAME}-attacker-egress",
    ):
        with contextlib.suppress(Exception):
            runner_send("DELETE", path, None)


def _web_probe_in_pod(
    runner_send: Send,
    namespace: str,
    *,
    api_group: str,
    image: str,
    step: str,
    pause: Callable[[float], None],
    keep_log: Callable[[str], None] | None = None,
    firewall_image: str | None = None,
) -> StepResult:
    """The runner starts one attacker pod with the step's fixed requests, waits for it to
    finish, reads what the site answered, and always deletes the pod.

    The attacker pod has no token and no rights. The stand-in pod admits only pods labelled as
    attackers, so the step's requests reach it and nothing else.

    For the two feature 70 steps (:data:`tremor.web_probes.FIREWALL_STEPS`), the attacker pod
    is pointed at a LeWAF firewall in front of the decoy site instead of the site itself, so
    the rewrites are judged against the firewall's own request parsing. Without
    ``firewall_image`` those two steps are skipped before anything is sent.
    """
    ai = step in AI_STEPS
    firewall = step in FIREWALL_STEPS
    target = DECOY_AI_NAME if ai else WEB_TARGET_NAME
    port = AI_PORT if ai else WEB_PORT
    pods = f"/api/v1/namespaces/{namespace}/pods"
    target_status, target_ip = _target_address(runner_send, pods, target, pause)
    if not target_ip:
        return StepResult(
            step=step,
            status=target_status,
            outcome="error",
            detail=f"{target} has no address, so nothing was sent",
        )
    if firewall:
        if not firewall_image:
            return StepResult(
                step=step,
                status=0,
                outcome="skipped",
                detail="no firewall image, so nothing was sent",
            )
        fw_status, fw_ip = _run_firewall(
            runner_send,
            namespace,
            api_group=api_group,
            image=firewall_image,
            upstream_ip=target_ip,
            upstream_port=port,
            pause=pause,
        )
        if not fw_ip:
            _cleanup_firewall(runner_send, namespace)
            return StepResult(
                step=step,
                status=fw_status,
                outcome="error",
                detail=f"{FIREWALL_TARGET_NAME} has no address, so nothing was sent",
            )
        send_ip, send_port = fw_ip, FIREWALL_PORT
    else:
        send_ip, send_port = target_ip, port
    try:
        pod = web_probe_pod(
            namespace,
            name=f"attack-{step}",
            image=image,
            api_group=api_group,
            step=step,
            target_ip=send_ip,
            port=send_port,
            requests=ai_request_set(step) if ai else None,
        )
        # ``target`` stays the decoy site, not the firewall, even when requests are sent
        # through it: its access log is what ARTEX reads, and the firewall keeps none.
        attacker = _run_attacker(
            runner_send,
            pods,
            pod,
            pause,
            target=target,
            keep_log=keep_log,
            polls=SLOW_STEP_POLLS.get(step, _WEB_POLLS),
        )
    finally:
        if firewall:
            _cleanup_firewall(runner_send, namespace)
    if not 200 <= attacker.created < 300:
        return StepResult(step=step, status=attacker.created, outcome=_outcome(attacker.created))
    answers = parse_web_log(attacker.logs)
    what = [f"{len(answers)} requests", f"answers {_counts(answers)}"]
    return _attacker_result(step, attacker, what)


def _inside_cluster(address: str) -> bool:
    """True for an address that is not routable on the internet."""
    try:
        return not ipaddress.ip_address(address).is_global
    except ValueError:
        return False


def _net_probe_in_pod(
    runner_send: Send,
    namespace: str,
    *,
    api_group: str,
    image: str,
    step: str,
    pause: Callable[[float], None],
    keep_log: Callable[[str], None] | None = None,
) -> StepResult:
    """As :func:`_web_probe_in_pod`, against the decoy listener."""
    pods = f"/api/v1/namespaces/{namespace}/pods"
    target_status, target_ip = _target_address(runner_send, pods, NET_TARGET_NAME, pause)
    if not _inside_cluster(target_ip):
        return StepResult(
            step=step,
            status=target_status,
            outcome="error",
            detail="decoy listener has no address inside the cluster, so nothing was sent",
        )
    pod = net_probe_pod(
        namespace,
        name=f"attack-{step}",
        image=image,
        api_group=api_group,
        step=step,
        target_ip=target_ip,
    )
    attacker = _run_attacker(
        runner_send, pods, pod, pause, target=NET_TARGET_NAME, keep_log=keep_log
    )
    if not 200 <= attacker.created < 300:
        return StepResult(step=step, status=attacker.created, outcome=_outcome(attacker.created))
    answers = parse_web_log(attacker.logs)
    lines = split_logs(attacker.target_log)
    what = [f"{len(answers)} actions", f"results {_counts(answers)}"]
    if keep_log is not None and not attacker.note:
        what.append(
            f"listener logged {len(lines['net'])} connections and {len(lines['sensor'])} lookups"
        )
    return _attacker_result(step, attacker, what)


def shell_step_objects(namespace: str) -> list[dict[str, Any]]:
    """The one extra Role and RoleBinding the shell step needs, in the decoy namespace.

    The decoy may exec into the throwaway pod by name and nothing else. Only the caller that
    chose the shell step adds these, so the base decoy role never grows.
    """
    from tremor.attack_setup import DECOY_SA

    role = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "Role",
        "metadata": {"name": "tremor-decoy-shell", "namespace": namespace},
        "rules": [
            {
                "apiGroups": [""],
                "resources": ["pods/exec"],
                "resourceNames": [SHELL_POD],
                # The client opens a websocket, which is a GET and is authorised as get.
                # Kubernetes 1.35 and later also ask for create.
                "verbs": ["get", "create"],
            }
        ],
    }
    binding = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": "tremor-decoy-shell", "namespace": namespace},
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "Role",
            "name": "tremor-decoy-shell",
        },
        "subjects": [{"kind": "ServiceAccount", "name": DECOY_SA, "namespace": namespace}],
    }
    return [role, binding]


def break_in_step_objects(namespace: str) -> list[dict[str, Any]]:
    """The one extra Role and RoleBinding the two break-in steps need, in the decoy namespace.

    The decoy may exec into either throwaway pod by name and nothing else. Only the caller
    that chose one of these steps adds these, so the base decoy role never grows.
    """
    from tremor.attack_setup import DECOY_SA

    role = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "Role",
        "metadata": {"name": "tremor-decoy-break-in", "namespace": namespace},
        "rules": [
            {
                "apiGroups": [""],
                "resources": ["pods/exec"],
                "resourceNames": [FAKE_SHELL_POD, FAKE_WRITE_POD],
                # As for the shell step: the websocket is a GET, and newer versions ask for create.
                "verbs": ["get", "create"],
            }
        ],
    }
    binding = {
        "apiVersion": "rbac.authorization.k8s.io/v1",
        "kind": "RoleBinding",
        "metadata": {"name": "tremor-decoy-break-in", "namespace": namespace},
        "roleRef": {
            "apiGroup": "rbac.authorization.k8s.io",
            "kind": "Role",
            "name": "tremor-decoy-break-in",
        },
        "subjects": [{"kind": "ServiceAccount", "name": DECOY_SA, "namespace": namespace}],
    }
    return [role, binding]


def live_runner_send(api_client: Any) -> Send:
    """A :data:`Send` for the runner's own identity, through the Kubernetes REST client.

    The header credentials come from the client's configuration, as its own requests add them.
    Client certificates are already held by the REST client. A refusal is returned as a status.
    """
    headers: dict[str, str] = {}
    for setting in api_client.configuration.auth_settings().values():
        if setting.get("in") == "header" and setting.get("value") is not None:
            headers[str(setting["key"])] = str(setting["value"])
    return _sender(api_client.rest_client, api_client.configuration.host, headers)


def live_exec(api_client: Any) -> ExecSend:
    """An :data:`ExecSend` over the pod exec subresource, made with the given API client.

    The caller builds ``api_client`` with the decoy's token and no other credentials.
    Not yet run against a real API server: the sandbox has no kubelet to exec into.
    """
    from kubernetes import stream
    from kubernetes.client import CoreV1Api
    from kubernetes.client.exceptions import ApiException

    core = CoreV1Api(api_client)
    # The generated method takes its headers as _headers; the handshake sends only those.
    auth = {
        k.lower(): v for k, v in api_client.default_headers.items() if k.lower() == "authorization"
    }

    def exec_send(namespace: str, pod: str, command: list[str]) -> tuple[int, str]:
        try:
            output = stream.stream(
                core.connect_get_namespaced_pod_exec,
                pod,
                namespace,
                container="shell",
                command=command,
                stderr=True,
                stdin=False,
                stdout=True,
                tty=False,
                _headers=auth,
            )
        except ApiException as exc:
            # A failed websocket handshake comes back as status 0, with the HTTP status in the
            # reason. Only that number is kept, never the rest of the text.
            match = _HANDSHAKE.search(str(exc.reason or ""))
            if match is not None:
                return int(match.group(1)), ""
            return int(exc.status or 0), ""
        return 200, str(output)

    return exec_send
