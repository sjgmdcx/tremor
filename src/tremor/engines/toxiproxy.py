"""Engine that breaks TCP connections through an installed Toxiproxy.

The application already connects through a Toxiproxy (https://github.com/Shopify/toxiproxy).
Tremor adds one toxic to the proxy the experiment names, in every pod behind its Service,
and deletes it on halt or restore. The toxic has a name of its own, and Tremor touches no
other: it never calls ``/reset``, which clears everybody's.

Tremor calls Toxiproxy's API through the Kubernetes API server's pod proxy. That works from
outside the cluster too, and reaches each pod, where a Service would pick one.

A toxic never expires, so before the first one Tremor starts a Job that deletes it when the
window is over, whatever has become of the run. See :mod:`tremor.toxic_timer`. Without that
Job there is no fault.
"""

from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from tremor.engines.base import (
    EngineError,
    Injection,
    RestoreResult,
    StopCheck,
    TargetSnapshot,
    UndoAction,
    UndoRecorder,
    describe_error,
    record_undo,
)
from tremor.engines.chaos_mesh import RUN_ID_LABEL, is_not_found
from tremor.engines.kubernetes import (
    DEFAULT_REQUEST_TIMEOUT,
    RESTORE_POLL_SECONDS,
    KubernetesEngine,
)
from tremor.schema import (
    MAX_PODS_CEILING,
    Experiment,
    TcpBandwidthFault,
    TcpFault,
    TcpLatencyFault,
    TcpProxy,
    TcpResetFault,
)
from tremor.toxic_timer import TOXIC_PREFIX, timer_job

UNDO_KIND = "clear-toxics"
#: Older versions can hang for good when a toxic is removed from a connection that is
#: already closed, and then answer no other call either (fixed in 2.13.0, their #760).
MIN_VERSION = (2, 13)
#: Toxiproxy counts in thousands of bytes per second.
RATE_STEP_BITS = 8_000

#: Seconds to wait for the timer Job. Its image may have to be pulled first.
DEFAULT_READY_TIMEOUT = 120.0
#: How long after the window the timer fires, so that a run in good health comes first.
GRACE_SECONDS = 30
#: The timer goes by the node's clock. More than this between it and ours is refused.
MAX_SKEW_SECONDS = 20
_POLL_SECONDS = 1.0
#: Toxiproxy sits out the wait of a tcp-reset before it removes one, up to MAX_RESET_MS.
_CALL_TIMEOUT = 20.0

Undo = Callable[[UndoAction], tuple[str, str]]


class ProxyApi(Protocol):
    def call(
        self,
        method: str,
        namespace: str,
        pod: str,
        port: int,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        """The status and the JSON of the answer. Raises if there was none."""
        ...


def _pod_path(namespace: str, pod: str, port: int, path: str) -> str:
    return f"/api/v1/namespaces/{namespace}/pods/{pod}:{port}/proxy{path}"


class PodApi:
    """HTTP calls to a port of one pod, through the Kubernetes API server."""

    def __init__(self, api_client: Any, *, timeout: float = _CALL_TIMEOUT) -> None:
        self._client = api_client
        self._timeout = timeout

    def call(
        self,
        method: str,
        namespace: str,
        pod: str,
        port: int,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        # The generated methods for this path cannot send a body.
        request = self._client.param_serialize(
            method=method,
            resource_path=_pod_path(namespace, pod, port, path),
            header_params={"Accept": "application/json", "Content-Type": "application/json"},
            body=body,
            auth_settings=["BearerToken"],
        )
        answer = self._client.call_api(*request, _request_timeout=self._timeout)
        try:
            return answer.status, json.loads(answer.read())
        except ValueError:
            return answer.status, None


# --- one toxic --------------------------------------------------------------------------


def _fault(experiment: Experiment) -> TcpFault:
    if not isinstance(experiment.fault, TcpFault):
        raise EngineError(
            f"the {ToxiproxyEngine.name} engine runs only TCP faults, not {experiment.fault.type!r}"
        )
    return experiment.fault


def check_supported(experiment: Experiment) -> None:
    """Raise for a value Toxiproxy cannot express. Contacts nothing."""
    fault = _fault(experiment)
    if isinstance(fault, TcpBandwidthFault) and fault.rate_bits % RATE_STEP_BITS:
        raise EngineError(
            f"Toxiproxy counts in kilobytes per second, so rate {fault.rate} has to be a "
            "multiple of 8kbit"
        )


def _toxic(fault: TcpFault, name: str) -> dict[str, Any]:
    kind: str
    if isinstance(fault, TcpLatencyFault):
        kind, attributes = "latency", {"latency": fault.latency_ms, "jitter": fault.jitter_ms}
    elif isinstance(fault, TcpBandwidthFault):
        kind, attributes = "bandwidth", {"rate": fault.rate_bits // RATE_STEP_BITS}
    else:
        kind = "reset_peer" if isinstance(fault, TcpResetFault) else "timeout"
        attributes = {"timeout": fault.after_ms}
    return {
        "name": name,
        "type": kind,
        "stream": fault.direction,
        "toxicity": fault.percent / 100,
        "attributes": attributes,
    }


def _said(answer: Any) -> str:
    """What went wrong, in the words of Toxiproxy or of the API server."""
    if isinstance(answer, dict):
        return str(answer.get("error") or answer.get("message") or "")
    return ""


def _too_old(version: str) -> bool:
    """A version that is not a number is somebody's own build, and gets the benefit."""
    found = re.match(r"v?(\d+)\.(\d+)", version)
    return found is not None and (int(found[1]), int(found[2])) < MIN_VERSION


class _Toxiproxies:
    """The Toxiproxy API in one pod or another, with its refusals explained."""

    def __init__(self, api: ProxyApi) -> None:
        self._api = api

    def _call(
        self,
        method: str,
        namespace: str,
        pod: str,
        port: int,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        """Any answer below 300, or a 404. Raises :class:`EngineError` for the rest."""
        where = f"Toxiproxy's API in pod {pod}, port {port},"
        try:
            status, answer = self._api.call(method, namespace, pod, port, path, body)
        except Exception as exc:
            raise EngineError(f"{where} could not be called: {describe_error(exc)}") from exc
        if status < 300 or status == 404:
            return status, answer
        why = {
            401: "it wants a token (TOXIPROXY_AUTH_TOKEN), which the Kubernetes API server "
            "does not pass on; limit who can reach it with a NetworkPolicy instead",
            403: "Tremor may not use pods/proxy in this namespace, or an admission policy "
            "refused the call",
            503: "does it listen on every address (-host=0.0.0.0)?",
        }.get(status)
        text = f"{where} answered HTTP {status}: {_said(answer)}"
        raise EngineError(f"{text}; {why}" if why else text)

    def version(self, namespace: str, pod: str, port: int) -> str:
        status, answer = self._call("GET", namespace, pod, port, "/version")
        if status == 404 or not isinstance(answer, dict) or "version" not in answer:
            raise EngineError(f"port {port} of pod {pod} is not a Toxiproxy API")
        return str(answer["version"])

    def proxy(self, namespace: str, pod: str, port: int, proxy: str) -> dict[str, Any]:
        status, answer = self._call("GET", namespace, pod, port, f"/proxies/{proxy}")
        if status == 404 or not isinstance(answer, dict):
            raise EngineError(f"there is no proxy {proxy!r} in pod {pod}: {_said(answer)}")
        return answer

    def add(self, namespace: str, pod: str, port: int, proxy: str, toxic: dict[str, Any]) -> None:
        path = f"/proxies/{proxy}/toxics"
        status, answer = self._call("POST", namespace, pod, port, path, toxic)
        if status == 404:
            raise EngineError(f"proxy {proxy!r} in pod {pod} has gone: {_said(answer)}")

    def has(self, namespace: str, pod: str, port: int, proxy: str, toxic: str) -> bool:
        path = f"/proxies/{proxy}/toxics/{toxic}"
        return self._call("GET", namespace, pod, port, path)[0] != 404

    def remove(self, namespace: str, pod: str, port: int, proxy: str, toxic: str) -> bool:
        """False if it was not there. That goes for a pod that has gone as well: toxics are
        kept in memory, so they went with it."""
        path = f"/proxies/{proxy}/toxics/{toxic}"
        return self._call("DELETE", namespace, pod, port, path)[0] != 404


def toxics_undoer(
    batch_v1: Any, api: ProxyApi, *, request_timeout: float = DEFAULT_REQUEST_TIMEOUT
) -> Undo:
    """Take a run's toxic out of every pod, and then its timer Job away."""
    toxiproxies = _Toxiproxies(api)

    def undo(action: UndoAction) -> tuple[str, str]:
        p = action.params
        what = f"toxic {p['toxic']} on proxy {p['proxy']}"
        removed, problems = [], []
        for pod in p["pods"].split(","):
            try:
                if toxiproxies.remove(p["namespace"], pod, int(p["port"]), p["proxy"], p["toxic"]):
                    removed.append(pod)
            except EngineError as exc:
                problems.append(str(exc))
        if problems:
            raise EngineError(
                f"{what} may still be there; job/{p['job']} in {p['jobNamespace']} goes on "
                f"trying once the fault window is over: {'; '.join(problems)}"
            )
        note = ""
        try:
            batch_v1.delete_namespaced_job(
                p["job"],
                p["jobNamespace"],
                propagation_policy="Background",
                _request_timeout=request_timeout,
            )
        except Exception as exc:
            if not is_not_found(exc):
                note = (
                    f"; its timer, job/{p['job']}, could not be deleted and ends by itself: "
                    f"{describe_error(exc)}"
                )
        if removed:
            return "undone", f"removed {what} from pod(s) {', '.join(removed)}{note}"
        return "already-undone", f"{what} is already gone{note}"

    return undo


# --- the engine -------------------------------------------------------------------------


def _url(address: str, port: int) -> str:
    return f"http://[{address}]:{port}" if ":" in address else f"http://{address}:{port}"


class ToxiproxyEngine:
    name = "toxiproxy"

    def __init__(
        self,
        core_v1: Any,
        batch_v1: Any,
        api: ProxyApi,
        *,
        namespace: str,
        image: str | None,
        service_account: str | None = None,
        apps_v1: Any = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        ready_timeout: float = DEFAULT_READY_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``namespace``, ``image`` and ``service_account`` are the timer Job's."""
        self._core = core_v1
        self._batch = batch_v1
        self._toxiproxies = _Toxiproxies(api)
        self._undoer = toxics_undoer(batch_v1, api, request_timeout=request_timeout)
        self._namespace = namespace
        self._image = image
        self._service_account = service_account
        self._timeout = request_timeout
        self._ready_timeout = ready_timeout
        self._sleep = sleep
        self._clock = clock
        self._pods = KubernetesEngine(
            core_v1, apps_v1=apps_v1, request_timeout=request_timeout, sleep=sleep, clock=clock
        )
        self._recorder: UndoRecorder | None = None
        self._run_id: str | None = None
        self._stop_check: StopCheck | None = None
        #: Undoes the latest injection. None if nothing was changed.
        self._action: UndoAction | None = None

    @classmethod
    def from_kubeconfig(
        cls,
        context: str | None = None,
        *,
        namespace: str,
        image: str | None,
        service_account: str | None,
    ) -> ToxiproxyEngine:
        from kubernetes import client

        from tremor.kube import api_client

        api = api_client(context)
        return cls(
            core_v1=client.CoreV1Api(api),
            batch_v1=client.BatchV1Api(api),
            api=PodApi(api),
            apps_v1=client.AppsV1Api(api),
            namespace=namespace,
            image=image,
            service_account=service_account,
        )

    def set_stop_check(self, check: StopCheck | None) -> None:
        self._stop_check = check

    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        self._recorder = recorder
        self._run_id = run_id

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        return self._pods.snapshot(experiment)

    # --- injection ----------------------------------------------------------------

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        fault = _fault(experiment)
        check_supported(experiment)
        proxy, namespace = fault.proxy, experiment.blast_radius.namespace
        self._action = None
        started = datetime.now(timezone.utc)
        if self._image is None:
            raise EngineError(
                "a TCP fault needs a Job that clears it if Tremor dies, and there is no image "
                "for it: set runner.jobImage in the tool config, or TREMOR_RUNNER_IMAGE, to "
                "your Tremor runner image"
            )
        self._pods.eligible(experiment)
        behind = self._proxy_pods(namespace, proxy)
        found = [self._inspect(namespace, p.metadata.name, proxy) for p in behind]
        details: dict[str, Any] = {
            "namespace": namespace,
            "pods": [p.metadata.name for p in behind],
            "listens": sorted({f["listen"] for f in found}),
            "upstreams": sorted({f["upstream"] for f in found}),
            "versions": sorted({f["version"] for f in found}),
        }
        if not dry_run:
            name = f"{TOXIC_PREFIX}{experiment.metadata.name[:40]}-{secrets.token_hex(3)}"
            action = self._undo_action(namespace, details["pods"], proxy, name)
            record_undo(self._recorder, action)
            # From here on something may exist, so restore has work to do.
            self._action = action
            self._start_timer(experiment, name, self._image, proxy, behind)
            for pod in details["pods"]:
                self._check_stop()
                self._toxiproxies.add(
                    namespace, pod, proxy.api_port, proxy.name, _toxic(fault, name)
                )
            details |= {"toxic": name, "timer": f"{self._namespace}/{name}"}
        return Injection(
            engine=self.name,
            fault_type=fault.type,
            targets=[proxy.ref],
            started_at=started,
            dry_run=dry_run,
            details=details,
        )

    def _check_stop(self) -> None:
        if self._stop_check is not None:
            self._stop_check()

    def _behind(self, namespace: str, service: str) -> list[Any]:
        """The running pods a Service sends connections to."""
        try:
            found = self._core.read_namespaced_service(
                service, namespace, _request_timeout=self._timeout
            )
        except Exception as exc:
            if is_not_found(exc):
                raise EngineError(
                    f"there is no Service {service!r} in namespace {namespace!r}"
                ) from exc
            raise EngineError(f"reading Service {service!r} failed: {describe_error(exc)}") from exc
        selector = found.spec.selector
        if not selector:
            raise EngineError(
                f"Service {service!r} has no selector, so Tremor cannot tell which pods are "
                "behind it"
            )
        labels = ",".join(f"{k}={v}" for k, v in sorted(selector.items()))
        return self._pods.running_pods(namespace, labels)

    def _proxy_pods(self, namespace: str, proxy: TcpProxy) -> list[Any]:
        """Every Toxiproxy a connection may go through. One left out would let some pass."""
        pods = self._behind(namespace, proxy.service)
        if not pods:
            raise EngineError(f"there are no running pods behind Service {proxy.service!r}")
        if len(pods) > MAX_PODS_CEILING:
            raise EngineError(
                f"there are {len(pods)} pods behind Service {proxy.service!r}, and Tremor "
                f"changes at most {MAX_PODS_CEILING}"
            )
        lost = [p.metadata.name for p in pods if not p.status.pod_ip]
        if lost:
            raise EngineError(f"pod(s) {', '.join(lost)} have no address yet")
        return pods

    def _inspect(self, namespace: str, pod: str, proxy: TcpProxy) -> dict[str, str]:
        """Where the proxy leads, refusing one that the fault would miss or mix with."""
        port = proxy.api_port
        version = self._toxiproxies.version(namespace, pod, port)
        if _too_old(version):
            raise EngineError(
                f"pod {pod} runs Toxiproxy {version}, which can hang for good when a toxic is "
                "removed; Tremor needs 2.13 or later"
            )
        found = self._toxiproxies.proxy(namespace, pod, port, proxy.name)
        if not found.get("enabled"):
            raise EngineError(f"proxy {proxy.name!r} in pod {pod} is disabled")
        toxics = sorted(str(t.get("name")) for t in found.get("toxics") or [])
        if toxics:
            raise EngineError(
                f"proxy {proxy.name!r} already has toxic {', '.join(toxics)} in pod {pod}, and "
                "the two would mix; remove it first, with tremor recover if its name starts "
                f"with {TOXIC_PREFIX}"
            )
        return {
            "listen": str(found.get("listen")),
            "upstream": str(found.get("upstream")),
            "version": version,
        }

    def _undo_action(
        self, namespace: str, pods: list[str], proxy: TcpProxy, name: str
    ) -> UndoAction:
        path = f"/proxies/{proxy.name}/toxics/{name}"
        return UndoAction(
            kind=UNDO_KIND,
            label=f"remove toxic {name} from proxy {proxy.name} in pod(s) {', '.join(pods)}",
            manual="; ".join(
                f'kubectl delete --raw "{_pod_path(namespace, pod, proxy.api_port, path)}"'
                for pod in pods
            ),
            params={
                "namespace": namespace,
                "pods": ",".join(pods),
                "port": str(proxy.api_port),
                "proxy": proxy.name,
                "toxic": name,
                "jobNamespace": self._namespace,
                "job": name,
            },
        )

    def _start_timer(
        self, experiment: Experiment, name: str, image: str, proxy: TcpProxy, pods: list[Any]
    ) -> None:
        """Create the Job that clears the toxic, and wait until it has reached every pod."""
        labels = {"tremor.dev/experiment": experiment.metadata.name}
        if self._run_id is not None:
            labels[RUN_ID_LABEL] = self._run_id
        seconds = self._ready_timeout + experiment.duration_seconds + GRACE_SECONDS
        now = datetime.now(timezone.utc)
        body = timer_job(
            name=name,
            namespace=self._namespace,
            image=image,
            service_account=self._service_account,
            labels=labels,
            seconds=seconds,
            until=now + timedelta(seconds=seconds),
            proxy=proxy.name,
            toxic=name,
            apis=[_url(p.status.pod_ip, proxy.api_port) for p in pods],
        )
        where = f"job/{name} in namespace {self._namespace}, which clears the fault if Tremor dies,"
        try:
            created = self._batch.create_namespaced_job(
                self._namespace, body, _request_timeout=self._timeout
            )
        except Exception as exc:
            raise EngineError(f"{where} could not be created: {describe_error(exc)}") from exc
        skew = (created.metadata.creation_timestamp - now).total_seconds()
        if abs(skew) > MAX_SKEW_SECONDS:
            raise EngineError(
                f"this machine's clock and the cluster's differ by {abs(skew):.0f}s, so the "
                "timer that clears the fault would not fire when it should"
            )
        start = self._clock()
        while True:
            self._check_stop()
            try:
                job = self._batch.read_namespaced_job(
                    name, self._namespace, _request_timeout=self._timeout
                )
            except Exception as exc:
                raise EngineError(f"{where} could not be read: {describe_error(exc)}") from exc
            if job.status.ready:
                return
            waited = self._clock() - start
            if waited >= self._ready_timeout:
                raise EngineError(
                    f"{where} was not ready within {self._ready_timeout:.0f}s, so nothing was "
                    "injected. It has to pull its image and reach Toxiproxy's API. See "
                    f"kubectl -n {self._namespace} describe job {name}, before the restore "
                    "deletes it, and its Events after that"
                )
            self._sleep(min(_POLL_SECONDS, self._ready_timeout - waited))

    # --- during and after -----------------------------------------------------------

    def fault_doubt(self, injection: Injection) -> str | None:
        d = injection.details
        action = self._action
        if action is None:
            return None
        p = action.params
        try:
            gone = [
                pod
                for pod in d["pods"]
                if not self._toxiproxies.has(
                    p["namespace"], pod, int(p["port"]), p["proxy"], p["toxic"]
                )
            ]
            service = injection.targets[0].split("/", 1)[0]
            now = {pod.metadata.name for pod in self._behind(p["namespace"], service)}
        except EngineError as exc:
            return f"could not check that the fault lasted: {exc}"
        if gone:
            return (
                f"the toxic was gone from pod(s) {', '.join(gone)} before the fault window ended; "
                "a Toxiproxy that restarts forgets its toxics"
            )
        new = sorted(now - set(d["pods"]))
        if new:
            return (
                f"pod(s) {', '.join(new)} joined Service {service!r} during the fault, and "
                "connections through them were not touched"
            )
        return None

    def halt(self, injection: Injection) -> str:
        if self._action is None:
            return "nothing was changed"
        return self._undoer(self._action)[1]

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        action = self._action
        if action is None:
            return self._pods.restore(experiment, before)
        timeout = experiment.restore.timeout_seconds
        start = self._clock()
        while True:
            try:
                _, note = self._undoer(action)
                break
            except EngineError as exc:
                waited = self._clock() - start
                if waited >= timeout:
                    return RestoreResult(
                        ok=False,
                        detail=f"the fault may still be there after {waited:.1f}s: {exc}",
                        waited_seconds=waited,
                        manual_actions=[action.manual],
                    )
                self._sleep(min(RESTORE_POLL_SECONDS, timeout - waited))
        undone = self._clock() - start
        result = self._pods.restore(experiment, before)
        return result.model_copy(
            update={
                "detail": f"{note}; {result.detail}",
                "waited_seconds": result.waited_seconds + undone,
            }
        )
