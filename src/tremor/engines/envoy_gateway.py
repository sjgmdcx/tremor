"""Engine that delays or aborts HTTP requests through Envoy Gateway.

Tremor creates one ``BackendTrafficPolicy`` (``gateway.envoyproxy.io/v1alpha1``) of its own
that targets the route named in the experiment, waits until Envoy Gateway accepts it, and
deletes it on halt or restore. It changes no object that somebody else owns, and nothing it
does needs a privileged pod.

Envoy Gateway lets a route have only one policy: a second one is ignored, and a policy on
one rule of the route hides that rule from ours. So a route that has a policy already is
refused. A policy on the Gateway is no obstacle, because ours asks to be merged with it.
Without that the Gateway's timeouts, retries and limits would stop applying to the route
for as long as the fault lasts.

The requests are hit in the Gateway, before they reach a pod. Calls that do not come through
the Gateway are not affected.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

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
from tremor.engines.chaos_mesh import RUN_ID_LABEL, is_not_found, was_refused
from tremor.engines.kubernetes import DEFAULT_REQUEST_TIMEOUT, KubernetesEngine
from tremor.schema import Experiment, HttpDelayFault, HttpFault, HttpRoute

GROUP = "gateway.envoyproxy.io"
VERSION = "v1alpha1"
KIND = "BackendTrafficPolicy"
PLURAL = "backendtrafficpolicies"
ROUTE_GROUP = "gateway.networking.k8s.io"
ROUTE_VERSION = "v1"

#: Seconds to wait for Envoy Gateway to accept the policy, and for a deleted one to go.
DEFAULT_READY_TIMEOUT = 30.0
_POLL_SECONDS = 0.5


def _fault(experiment: Experiment) -> tuple[HttpFault, HttpRoute]:
    fault = experiment.fault
    if not isinstance(fault, HttpFault) or fault.route is None:
        raise EngineError(
            f"the {EnvoyGatewayEngine.name} engine runs only http-delay and http-abort on a "
            f"route, not {fault.type!r}"
        )
    return fault, fault.route


def _ref(route: HttpRoute) -> str:
    return f"{route.kind.lower()}/{route.name}"


def _fault_injection(fault: HttpFault) -> dict[str, Any]:
    if isinstance(fault, HttpDelayFault):
        return {"delay": {"fixedDelay": f"{fault.delay_ms}ms", "percentage": fault.percent}}
    return {"abort": {"httpStatus": fault.status, "percentage": fault.percent}}


def _requirement_met(requirement: dict[str, Any], labels: dict[str, str]) -> bool:
    key, values = requirement["key"], requirement.get("values") or []
    operator = requirement["operator"]
    if operator == "In":
        return bool(labels.get(key) in values)
    if operator == "NotIn":
        return bool(labels.get(key) not in values)
    return bool((key in labels) == (operator == "Exists"))


def _targets_route(policy: dict[str, Any], route: dict[str, Any], kind: str) -> bool:
    """Whether a policy in the route's namespace is attached to the route or one of its rules."""
    spec = policy.get("spec") or {}
    refs = [
        *([spec["targetRef"]] if spec.get("targetRef") else []),
        *(spec.get("targetRefs") or []),
    ]
    name = route["metadata"]["name"]
    if any(
        (r.get("group"), r.get("kind"), r.get("name")) == (ROUTE_GROUP, kind, name) for r in refs
    ):
        return True
    labels = route["metadata"].get("labels") or {}
    return any(
        selector.get("group", ROUTE_GROUP) == ROUTE_GROUP
        and selector.get("kind") == kind
        and all(labels.get(k) == v for k, v in (selector.get("matchLabels") or {}).items())
        and all(_requirement_met(r, labels) for r in selector.get("matchExpressions") or [])
        for selector in spec.get("targetSelectors") or []
    )


def _gateway(ancestor: dict[str, Any], namespace: str) -> str:
    ref = ancestor.get("ancestorRef") or {}
    text = f"{ref.get('namespace') or namespace}/{ref.get('name')}"
    return f"{text}/{ref['sectionName']}" if ref.get("sectionName") else text


def _accepted_by(policy: dict[str, Any], namespace: str) -> list[str]:
    """The Gateways where the policy is in force, or none if they have not all answered.

    Raises :class:`EngineError` if any of them turned it down.
    """
    generation = policy["metadata"].get("generation") or 0
    accepted: list[str] = []
    waiting = False
    for ancestor in (policy.get("status") or {}).get("ancestors") or []:
        where = _gateway(ancestor, namespace)
        conditions = {
            c["type"]: c
            for c in ancestor.get("conditions") or []
            if (c.get("observedGeneration") or 0) >= generation
        }
        verdict = conditions.get("Accepted")
        overridden = conditions.get("Overridden")
        if verdict is not None and verdict.get("status") == "False":
            raise EngineError(
                f"Envoy Gateway turned the fault down for {where}: {verdict.get('reason')}: "
                f"{verdict.get('message')}"
            )
        if overridden is not None and overridden.get("status") == "True":
            raise EngineError(
                f"the fault would miss part of the route for {where}: {overridden.get('message')}"
            )
        if verdict is not None and verdict.get("status") == "True":
            accepted.append(where)
        else:
            waiting = True
    return [] if waiting else accepted


class EnvoyGatewayEngine:
    name = "envoy-gateway"

    def __init__(
        self,
        core_v1: Any,
        custom_objects: Any,
        *,
        apps_v1: Any = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        ready_timeout: float = DEFAULT_READY_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api = core_v1
        self._custom = custom_objects
        self._timeout = request_timeout
        self._ready_timeout = ready_timeout
        self._sleep = sleep
        self._clock = clock
        self._native = KubernetesEngine(
            core_v1, apps_v1=apps_v1, request_timeout=request_timeout, sleep=sleep, clock=clock
        )
        #: Namespace and name of each policy that may exist.
        self._active: set[tuple[str, str]] = set()
        self._recorder: UndoRecorder | None = None
        self._run_id: str | None = None
        self._stop_check: StopCheck | None = None

    @classmethod
    def from_kubeconfig(cls, context: str | None = None) -> EnvoyGatewayEngine:
        from kubernetes import client

        from tremor.kube import load_config

        load_config(context)
        return cls(
            core_v1=client.CoreV1Api(),
            custom_objects=client.CustomObjectsApi(),
            apps_v1=client.AppsV1Api(),
        )

    def set_stop_check(self, check: StopCheck | None) -> None:
        self._stop_check = check

    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        self._recorder = recorder
        self._run_id = run_id

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        return self._native.snapshot(experiment)

    # --- injection ----------------------------------------------------------------

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        fault, target = _fault(experiment)
        namespace = experiment.blast_radius.namespace
        started = datetime.now(timezone.utc)
        route = self._read_route(namespace, target)
        pods = self._pods_behind(experiment, route, target)
        self._check_no_other_policy(namespace, route, target)
        details: dict[str, Any] = {"namespace": namespace, "podsBehind": pods}
        if not dry_run:
            name = f"tremor-{experiment.metadata.name[:40]}-{secrets.token_hex(3)}"
            gateways = self._create(namespace, name, self._body(experiment, fault, target, name))
            details |= {"policy": name, "gateways": gateways}
        return Injection(
            engine=self.name,
            fault_type=fault.type,
            targets=[fault.ref],
            started_at=started,
            dry_run=dry_run,
            details=details,
        )

    def _read_route(self, namespace: str, target: HttpRoute) -> dict[str, Any]:
        try:
            route: dict[str, Any] = self._custom.get_namespaced_custom_object(
                ROUTE_GROUP,
                ROUTE_VERSION,
                namespace,
                f"{target.kind.lower()}s",
                target.name,
                _request_timeout=self._timeout,
            )
        except Exception as exc:
            if is_not_found(exc):
                raise EngineError(
                    f"there is no {target.kind} {target.name!r} in namespace {namespace!r}"
                ) from exc
            raise EngineError(f"reading {_ref(target)} failed: {describe_error(exc)}") from exc
        return route

    def _pods_behind(
        self, experiment: Experiment, route: dict[str, Any], target: HttpRoute
    ) -> list[str]:
        """The running pods the route sends requests to. All must be in the blast radius,
        or whoever approved the experiment was told the wrong thing."""
        namespace, ref = experiment.blast_radius.namespace, _ref(target)
        services: set[str] = set()
        for rule in route["spec"].get("rules") or []:
            for backend in rule.get("backendRefs") or []:
                if backend.get("weight") == 0:
                    continue
                kind, name = backend.get("kind") or "Service", backend["name"]
                if kind != "Service" or backend.get("group"):
                    raise EngineError(
                        f"{ref} sends requests to {kind} {name!r}, and Tremor can find the "
                        "pods behind a Service only"
                    )
                if backend.get("namespace") not in (None, namespace):
                    raise EngineError(
                        f"{ref} sends requests to Service {name!r} in another namespace, "
                        f"{backend['namespace']!r}, outside the blast radius"
                    )
                services.add(name)
        if not services:
            raise EngineError(f"{ref} sends requests to no Service")

        inside = {p.metadata.name for p in self._native.eligible(experiment)}
        behind: set[str] = set()
        for name in sorted(services):
            pods = self._native.running_pods(namespace, self._selector(namespace, name))
            behind |= {p.metadata.name for p in pods}
        if not behind:
            raise EngineError(f"there are no running pods behind {ref}")
        if behind - inside:
            raise EngineError(
                f"{ref} also sends requests to pod(s) {', '.join(sorted(behind - inside))}, "
                "outside the blast radius; widen the blast radius to every pod behind the route"
            )
        return sorted(behind)

    def _selector(self, namespace: str, service: str) -> str:
        try:
            found = self._api.read_namespaced_service(
                service, namespace, _request_timeout=self._timeout
            )
        except Exception as exc:
            if is_not_found(exc):
                raise EngineError(
                    f"there is no Service {service!r} in namespace {namespace!r}"
                ) from exc
            raise EngineError(f"reading Service {service!r} failed: {describe_error(exc)}") from exc
        if not found.spec.selector:
            raise EngineError(
                f"Service {service!r} has no selector, so Tremor cannot tell which pods are "
                "behind it"
            )
        return ",".join(f"{k}={v}" for k, v in sorted(found.spec.selector.items()))

    def _check_no_other_policy(
        self, namespace: str, route: dict[str, Any], target: HttpRoute
    ) -> None:
        try:
            policies = self._custom.list_namespaced_custom_object(
                GROUP, VERSION, namespace, PLURAL, _request_timeout=self._timeout
            )["items"]
        except Exception as exc:
            hint = " (is Envoy Gateway installed?)" if is_not_found(exc) else ""
            raise EngineError(
                f"listing {KIND} objects in {namespace!r} failed{hint}: {describe_error(exc)}"
            ) from exc
        taken = [p["metadata"]["name"] for p in policies if _targets_route(p, route, target.kind)]
        if taken:
            raise EngineError(
                f"{_ref(target)} already has {KIND} {', '.join(sorted(taken))}, and Envoy Gateway "
                "applies only one to a route, so the fault would be ignored or would replace it"
            )

    def _body(
        self, experiment: Experiment, fault: HttpFault, target: HttpRoute, name: str
    ) -> dict[str, Any]:
        labels = {
            "app.kubernetes.io/managed-by": "tremor",
            "tremor.dev/experiment": experiment.metadata.name,
        }
        if self._run_id is not None:
            labels[RUN_ID_LABEL] = self._run_id
        return {
            "apiVersion": f"{GROUP}/{VERSION}",
            "kind": KIND,
            "metadata": {
                "name": name,
                "namespace": experiment.blast_radius.namespace,
                "labels": labels,
            },
            "spec": {
                "targetRefs": [{"group": ROUTE_GROUP, "kind": target.kind, "name": target.name}],
                "mergeType": "StrategicMerge",
                "faultInjection": _fault_injection(fault),
            },
        }

    def _create(self, namespace: str, name: str, body: dict[str, Any]) -> list[str]:
        """Create the policy and return the Gateways that applied it."""
        record_undo(
            self._recorder,
            UndoAction(
                kind="delete-chaos-object",
                label=f"delete {KIND} {namespace}/{name}",
                manual=f"kubectl -n {namespace} delete {PLURAL}.{GROUP} {name}",
                params={
                    "group": GROUP,
                    "version": VERSION,
                    "plural": PLURAL,
                    "kind": KIND,
                    "namespace": namespace,
                    "name": name,
                },
            ),
        )
        # Before the call: if it times out or is interrupted, the policy may exist anyway.
        self._active.add((namespace, name))
        try:
            self._custom.create_namespaced_custom_object(
                GROUP, VERSION, namespace, PLURAL, body, _request_timeout=self._timeout
            )
        except Exception as exc:
            if was_refused(exc):
                self._active.discard((namespace, name))
            raise EngineError(f"creating {KIND} {name!r} failed: {describe_error(exc)}") from exc
        try:
            return self._wait_accepted(namespace, name)
        except EngineError:
            self._delete(namespace, name)
            raise

    def _get(self, namespace: str, name: str) -> dict[str, Any] | None:
        try:
            policy: dict[str, Any] = self._custom.get_namespaced_custom_object(
                GROUP, VERSION, namespace, PLURAL, name, _request_timeout=self._timeout
            )
        except Exception as exc:
            if is_not_found(exc):
                return None
            raise EngineError(f"reading {KIND} {name!r} failed: {describe_error(exc)}") from exc
        return policy

    def _wait_accepted(self, namespace: str, name: str) -> list[str]:
        start = self._clock()
        while True:
            if self._stop_check is not None:
                self._stop_check()
            policy = self._get(namespace, name)
            if policy is None:
                raise EngineError(f"{KIND} {name!r} was deleted by somebody else")
            gateways = _accepted_by(policy, namespace)
            if gateways:
                return gateways
            waited = self._clock() - start
            if waited >= self._ready_timeout:
                raise EngineError(
                    f"Envoy Gateway did not accept {KIND} {name!r} within "
                    f"{self._ready_timeout:.0f}s; is the route attached to a Gateway that Envoy "
                    "Gateway manages?"
                )
            self._sleep(min(_POLL_SECONDS, self._ready_timeout - waited))

    # --- cleanup ------------------------------------------------------------------

    def _delete(self, namespace: str, name: str) -> bool:
        """Ask for deletion. False if the policy was already gone."""
        try:
            self._custom.delete_namespaced_custom_object(
                GROUP, VERSION, namespace, PLURAL, name, _request_timeout=self._timeout
            )
        except Exception as exc:
            if is_not_found(exc):
                self._active.discard((namespace, name))
                return False
            raise EngineError(f"deleting {KIND} {name!r} failed: {describe_error(exc)}") from exc
        return True

    def _wait_gone(self, namespace: str, name: str) -> None:
        start = self._clock()
        while self._get(namespace, name) is not None:
            waited = self._clock() - start
            if waited >= self._ready_timeout:
                raise EngineError(f"{KIND} {name!r} is still there after {waited:.0f}s")
            self._sleep(min(_POLL_SECONDS, self._ready_timeout - waited))
        self._active.discard((namespace, name))

    def halt(self, injection: Injection) -> str:
        name = injection.details.get("policy")
        if not name:
            return f"no {KIND} to delete"
        if self._delete(str(injection.details["namespace"]), str(name)):
            return f"deleted {KIND} {name}; new requests are no longer touched"
        return f"{KIND} {name} already deleted"

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        problems: list[str] = []
        for namespace, name in sorted(self._active):
            try:
                self._delete(namespace, name)
                self._wait_gone(namespace, name)
            except EngineError as exc:
                problems.append(str(exc))
        result = self._native.restore(experiment, before)
        if not problems:
            return result
        return RestoreResult(
            ok=False,
            detail=f"{result.detail}; cleanup incomplete: {'; '.join(problems)}",
            waited_seconds=result.waited_seconds,
        )
