"""HTTP faults through an Istio ``VirtualService``.

Istio's proxies hold requests back or answer them with an error when the VirtualService for
the host says so. Tremor needs no privileged pod for that, only the right to write one object.

**Which requests.** The proxy that applies the fault is the caller's sidecar, or in ambient
mode the waypoint in front of the service. A caller outside the mesh is not touched, and
Tremor cannot tell from here whether there are callers inside it.

**Whose object.** Sidecars use one VirtualService per host, and with two Istio does not say
which. So Tremor creates its own only if none covers the service, and otherwise refuses the
run. With ``fault.patchExisting`` it adds the fault to the routes of the one that is there,
if that one routes nothing else.

**Retries.** Istio turns off retries and timeouts on a route while it has a fault. An
experiment cannot test a route's own retry policy this way.

**Undo.** What was created is deleted. What was patched is put back from the routes recorded
in the fault ledger before the change. If somebody has changed them since, only the fault
blocks this run added are taken out. Nothing in the cluster ends the fault if Tremor dies:
``tremor recover`` does.

Istio does not report when the proxies have a change, so restore waits a fixed time after
the undo before anything is judged.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from tremor.engines.base import (
    ISTIO_ENGINE,
    EngineError,
    Injection,
    RestoreResult,
    TargetSnapshot,
    UndoAction,
    UndoRecorder,
    describe_error,
    record_undo,
)
from tremor.engines.kubernetes import (
    DEFAULT_REQUEST_TIMEOUT,
    RESTORE_POLL_SECONDS,
    KubernetesEngine,
)
from tremor.resources import label_prefix
from tremor.schema import Experiment, HttpAbortFault, HttpDelayFault, HttpFault
from tremor.targeting import Selection, Term

GROUP = "networking.istio.io"
VERSION = "v1"
PLURAL = "virtualservices"
_GATEWAY_API = ("gateway.networking.k8s.io", "v1")
_MANAGED_BY = "app.kubernetes.io/managed-by"
_WAYPOINT_LABEL = "istio.io/use-waypoint"
_AMBIENT_ANNOTATION = "ambient.istio.io/redirection"
#: How long the proxies get to pick up the undo. istiod waits up to 10 seconds to batch
#: changes in a busy mesh, and a fraction of a second in a quiet one.
SETTLE_SECONDS = 10.0
#: How often an undo re-reads an object that changed while it was being written.
CONFLICT_TRIES = 5
#: What tells Istio a port is not HTTP: its appProtocol, or else the first part of its name.
_NOT_HTTP = {"https", "tls", "tcp", "udp", "mongo", "mysql", "redis", "hbone"}

Undo = Callable[[UndoAction], tuple[str, str]]


def _status_code(exc: Exception) -> int | None:
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) else None


# --- which VirtualServices matter -------------------------------------------------------


def host_covers(host: str, namespace: str, service: str, service_namespace: str) -> bool:
    """Whether ``host``, in a VirtualService in ``namespace``, takes in the Service.

    The cluster's domain is not known here. A full name is recognised under any domain, and
    a wildcard over nothing but the domain only under the default one.
    """
    host = host.lower()
    if host == "*":
        return True
    in_namespace = f"{service_namespace}.svc"
    if host.startswith("*."):
        suffix = host[2:]
        return (
            suffix == in_namespace
            or suffix.startswith(f"{in_namespace}.")
            or f"{in_namespace}.cluster.local".endswith(f".{suffix}")
        )
    if "." not in host:
        return (host, namespace) == (service, service_namespace)
    full = f"{service}.{in_namespace}"
    return host in {f"{service}.{service_namespace}", full} or host.startswith(f"{full}.")


def _in_mesh(vs: dict[str, Any]) -> bool:
    """Whether it routes calls inside the mesh, and not only those through a gateway."""
    gateways = (vs.get("spec") or {}).get("gateways")
    return not gateways or "mesh" in gateways


def _name(vs: dict[str, Any]) -> str:
    return f"VirtualService {vs['metadata']['namespace']}/{vs['metadata']['name']}"


def _carries_http(port: Any) -> bool:
    """Whether Istio may route the port as HTTP. It looks inside a port that does not say."""
    if (getattr(port, "protocol", None) or "TCP") != "TCP":
        return False
    declared = getattr(port, "app_protocol", None)
    if declared:
        return declared.lower() not in _NOT_HTTP
    return (getattr(port, "name", None) or "").lower().partition("-")[0] not in _NOT_HTTP


def _seconds(milliseconds: int) -> str:
    """As a protobuf Duration, which has no unit but seconds."""
    return f"{milliseconds / 1000:.3f}".rstrip("0").rstrip(".") + "s"


def fault_block(fault: HttpFault) -> dict[str, Any]:
    """The ``fault`` of an Istio HTTP route."""
    share = {"percentage": {"value": fault.percent}}
    if isinstance(fault, HttpDelayFault):
        return {"delay": {**share, "fixedDelay": _seconds(fault.delay_ms)}}
    return {"abort": {**share, "httpStatus": fault.status}}


# --- the API ----------------------------------------------------------------------------


class _VirtualServices:
    """The few calls this engine makes on VirtualServices."""

    def __init__(self, custom_objects: Any, request_timeout: float) -> None:
        self._api = custom_objects
        self._timeout = request_timeout

    def all(self) -> list[dict[str, Any]]:
        try:
            found = self._api.list_cluster_custom_object(
                GROUP, VERSION, PLURAL, _request_timeout=self._timeout
            )
        except Exception as exc:
            hint = "; is Istio installed?" if _status_code(exc) == 404 else ""
            raise EngineError(
                "listing VirtualServices in every namespace, to find any for the same host, "
                f"failed: {describe_error(exc)}{hint}"
            ) from exc
        return list(found.get("items") or [])

    def read(self, namespace: str, name: str) -> dict[str, Any] | None:
        """The object. None if it does not exist."""
        try:
            found: dict[str, Any] = self._api.get_namespaced_custom_object(
                GROUP, VERSION, namespace, PLURAL, name, _request_timeout=self._timeout
            )
        except Exception as exc:
            if _status_code(exc) == 404:
                return None
            raise EngineError(
                f"reading VirtualService {namespace}/{name} failed: {describe_error(exc)}"
            ) from exc
        return found

    def create(self, body: dict[str, Any], *, dry_run: bool) -> None:
        namespace = body["metadata"]["namespace"]
        try:
            self._api.create_namespaced_custom_object(
                GROUP,
                VERSION,
                namespace,
                PLURAL,
                body,
                _request_timeout=self._timeout,
                **({"dry_run": "All"} if dry_run else {}),
            )
        except Exception as exc:
            raise EngineError(
                f"creating VirtualService {namespace}/{body['metadata']['name']} failed: "
                f"{describe_error(exc)}"
            ) from exc

    def delete(self, namespace: str, name: str) -> bool:
        """True if it was there."""
        try:
            self._api.delete_namespaced_custom_object(
                GROUP, VERSION, namespace, PLURAL, name, _request_timeout=self._timeout
            )
        except Exception as exc:
            if _status_code(exc) == 404:
                return False
            raise EngineError(
                f"deleting VirtualService {namespace}/{name} failed: {describe_error(exc)}"
            ) from exc
        return True

    def patch(
        self, found: dict[str, Any], operations: list[dict[str, Any]], *, dry_run: bool = False
    ) -> bool:
        """Change the object as it was read. False if it has changed since."""
        meta = found["metadata"]
        # Not a test operation: a wrong version is then a plain 409 Conflict.
        unchanged = {
            "op": "replace",
            "path": "/metadata/resourceVersion",
            "value": meta["resourceVersion"],
        }
        try:
            self._api.patch_namespaced_custom_object(
                GROUP,
                VERSION,
                meta["namespace"],
                PLURAL,
                meta["name"],
                [unchanged, *operations],
                _request_timeout=self._timeout,
                **({"dry_run": "All"} if dry_run else {}),
            )
        except Exception as exc:
            if _status_code(exc) == 409:
                return False
            raise EngineError(f"changing {_name(found)} failed: {describe_error(exc)}") from exc
        return True


def _http(vs: dict[str, Any]) -> list[dict[str, Any]]:
    return list((vs.get("spec") or {}).get("http") or [])


def _remove_faults(indexes: list[int]) -> list[dict[str, Any]]:
    return [{"op": "remove", "path": f"/spec/http/{i}/fault"} for i in indexes]


class IstioEngine:
    name = ISTIO_ENGINE

    def __init__(
        self,
        core_v1: Any,
        custom_objects: Any,
        *,
        apps_v1: Any = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._core = core_v1
        self._custom = custom_objects
        self._timeout = request_timeout
        self._sleep = sleep
        self._clock = clock
        self._objects = _VirtualServices(custom_objects, request_timeout)
        self._pods = KubernetesEngine(
            core_v1, apps_v1=apps_v1, request_timeout=request_timeout, sleep=sleep, clock=clock
        )
        self._undoers: dict[str, Undo] = {
            "delete-virtual-service": created_undoer(
                custom_objects, request_timeout=request_timeout
            ),
            "restore-virtual-service": patched_undoer(
                custom_objects, request_timeout=request_timeout
            ),
        }
        #: The undo of the change this engine made, or tried to make.
        self._action: UndoAction | None = None
        self._undone_at: float | None = None
        self._recorder: UndoRecorder | None = None
        self._run_id: str | None = None

    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        self._recorder = recorder
        self._run_id = run_id

    @classmethod
    def from_kubeconfig(cls, context: str | None = None) -> IstioEngine:
        from kubernetes import client

        from tremor.kube import load_config

        load_config(context)
        return cls(client.CoreV1Api(), client.CustomObjectsApi(), apps_v1=client.AppsV1Api())

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        return self._pods.snapshot(experiment)

    # --- checks before the change --------------------------------------------------------

    def _read_service(self, namespace: str, name: str) -> Any:
        try:
            return self._core.read_namespaced_service(
                name, namespace, _request_timeout=self._timeout
            )
        except Exception as exc:
            if _status_code(exc) == 404:
                raise EngineError(f"service/{name} not found in namespace {namespace!r}") from exc
            raise EngineError(
                f"reading service/{name} in {namespace!r} failed: {describe_error(exc)}"
            ) from exc

    def _check_service(self, experiment: Experiment, name: str) -> None:
        """Refuse a Service whose requests this fault cannot reach, or that reaches pods
        outside the blast radius."""
        br = experiment.blast_radius
        found = self._read_service(br.namespace, name)
        if found.spec.type == "ExternalName":
            raise EngineError(f"service/{name} is an ExternalName, with no pods of its own")
        if not found.spec.selector:
            raise EngineError(f"service/{name} has no selector, so its pods are not known")
        if not any(_carries_http(port) for port in found.spec.ports or []):
            raise EngineError(
                f"service/{name}: none of its ports carries HTTP as Istio sees it, from the "
                "port's appProtocol or name, so an HTTP fault would do nothing"
            )
        selector = Selection(
            None, tuple(Term(k, "In", (v,)) for k, v in found.spec.selector.items())
        )
        pods = self._pods.running_pods(br.namespace, str(selector))
        if not pods:
            raise EngineError(f"no running pods behind service/{name} in {br.namespace!r}")
        inside = {
            p.metadata.name
            for p in self._pods.running_pods(br.namespace, str(self._pods.selection(experiment)))
        }
        outside = [p.metadata.name for p in pods if p.metadata.name not in inside]
        if outside:
            raise EngineError(
                f"service/{name} has pods outside the blast radius (pods {br.pods_text()}): "
                f"{', '.join(outside)}"
            )
        self._check_waypoint(br.namespace, found, pods)

    def _check_waypoint(self, namespace: str, service: Any, pods: list[Any]) -> None:
        """In ambient mode only a waypoint reads HTTP. Without one the fault does nothing."""
        if not any(
            (getattr(p.metadata, "annotations", None) or {}).get(_AMBIENT_ANNOTATION) == "enabled"
            for p in pods
        ):
            return
        waypoint = (service.metadata.labels or {}).get(_WAYPOINT_LABEL)
        if waypoint is None:
            try:
                space = self._core.read_namespace(namespace, _request_timeout=self._timeout)
            except Exception as exc:
                raise EngineError(
                    f"reading namespace {namespace!r} failed: {describe_error(exc)}"
                ) from exc
            waypoint = (space.metadata.labels or {}).get(_WAYPOINT_LABEL)
        if waypoint in (None, "none"):
            raise EngineError(
                f"service/{service.metadata.name} is in an ambient mesh with no waypoint "
                f"(label {_WAYPOINT_LABEL}), so no proxy would apply an HTTP fault"
            )

    def _check_gateway_api(self, namespace: str, service: str) -> None:
        """Istio leaves it undefined which wins, a VirtualService or a route on the Service."""
        for plural in ("httproutes", "grpcroutes"):
            try:
                found = self._custom.list_namespaced_custom_object(
                    *_GATEWAY_API, namespace, plural, _request_timeout=self._timeout
                )
            except Exception as exc:
                if _status_code(exc) == 404:
                    continue  # the Gateway API is not installed
                raise EngineError(
                    f"listing {plural} in {namespace!r} failed: {describe_error(exc)}"
                ) from exc
            for route in found.get("items") or []:
                for parent in (route.get("spec") or {}).get("parentRefs") or []:
                    if (parent.get("kind"), parent.get("name")) == ("Service", service):
                        raise EngineError(
                            f"service/{service} is routed by the Gateway API "
                            f"({plural}/{route['metadata']['name']}), and Istio does not define "
                            "what a VirtualService beside it does"
                        )

    def _existing(self, namespace: str, service: str, *, patch: bool) -> dict[str, Any] | None:
        """The VirtualService to patch, or None if there is none and Tremor may create one."""
        found = [
            vs
            for vs in self._objects.all()
            if _in_mesh(vs)
            and any(
                host_covers(h, vs["metadata"]["namespace"], service, namespace)
                for h in (vs.get("spec") or {}).get("hosts") or []
            )
        ]
        for vs in found:
            if (vs["metadata"].get("labels") or {}).get(_MANAGED_BY) == "tremor":
                raise EngineError(
                    f"{_name(vs)} is from another Tremor run on service/{service}; if that run "
                    "is over, tremor recover removes it"
                )
        if not found:
            return None
        names = ", ".join(_name(vs) for vs in found)
        if not patch:
            raise EngineError(
                f"service/{service} is already routed by {names}, and a second one for the same "
                "host may be ignored; set fault.patchExisting: true to add the fault to it"
            )
        if len(found) > 1:
            raise EngineError(
                f"service/{service} is routed by more than one: {names}; Istio does not say "
                "which it uses"
            )
        return self._patchable(found[0], namespace, service)

    @staticmethod
    def _patchable(vs: dict[str, Any], namespace: str, service: str) -> dict[str, Any]:
        """The same object, if the fault can go on it and on nothing but this Service."""
        if vs["metadata"]["namespace"] != namespace:
            raise EngineError(
                f"{_name(vs)} is in another namespace than the blast radius, so it is not patched"
            )
        others = [
            h
            for h in vs["spec"]["hosts"]
            if "*" in h or not host_covers(h, namespace, service, namespace)
        ]
        if others:
            raise EngineError(
                f"{_name(vs)} also routes {', '.join(others)}, so patching it would reach "
                f"beyond service/{service}"
            )
        routes = _http(vs)
        if any("delegate" in route for route in routes):
            raise EngineError(f"{_name(vs)} hands routes to a delegate, which is not supported")
        if any("fault" in route for route in routes):
            raise EngineError(f"{_name(vs)} already has a fault")
        if not any(route.get("route") for route in routes):
            raise EngineError(f"{_name(vs)} has no HTTP route to a destination")
        return vs

    # --- injection ---------------------------------------------------------------------------

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        fault = experiment.fault
        if not isinstance(fault, HttpDelayFault | HttpAbortFault) or fault.service is None:
            raise EngineError(
                f"the {self.name} engine runs only HTTP faults on a service, not {fault.type!r}"
            )
        namespace, service = experiment.blast_radius.namespace, fault.service
        started = datetime.now(timezone.utc)
        self._check_service(experiment, service)
        self._check_gateway_api(namespace, service)
        existing = self._existing(namespace, service, patch=bool(fault.patch_existing))
        if existing is None:
            details = self._create(experiment, service, fault_block(fault), dry_run=dry_run)
        else:
            details = self._patch(existing, fault_block(fault), dry_run=dry_run)
        return Injection(
            engine=self.name,
            fault_type=fault.type,
            targets=[fault.ref],
            started_at=started,
            dry_run=dry_run,
            details={"namespace": namespace, **details},
        )

    def _create(
        self, experiment: Experiment, service: str, block: dict[str, Any], *, dry_run: bool
    ) -> dict[str, Any]:
        namespace = experiment.blast_radius.namespace
        name = f"tremor-{experiment.metadata.name[:40]}-{secrets.token_hex(3)}"
        labels = {
            _MANAGED_BY: "tremor",
            f"{label_prefix()}/experiment": experiment.metadata.name,
        }
        if self._run_id is not None:
            labels[f"{label_prefix()}/run-id"] = self._run_id
        body = {
            "apiVersion": f"{GROUP}/{VERSION}",
            "kind": "VirtualService",
            "metadata": {"name": name, "namespace": namespace, "labels": labels},
            "spec": {
                # Istio completes a name without dots from the object's own namespace, which
                # spares Tremor from knowing the cluster's domain.
                "hosts": [service],
                # A mesh can default to less, and callers elsewhere would then be spared.
                "exportTo": ["*"],
                "http": [
                    {
                        "name": "tremor",
                        "fault": block,
                        "route": [{"destination": {"host": service}}],
                    }
                ],
            },
        }
        if not dry_run:
            self._record(
                UndoAction(
                    kind="delete-virtual-service",
                    label=f"delete VirtualService {namespace}/{name}",
                    manual=f"kubectl -n {namespace} delete {PLURAL}.{GROUP} {name}",
                    params={"namespace": namespace, "name": name},
                )
            )
        self._objects.create(body, dry_run=dry_run)
        return {"virtualService": name, "change": "created"}

    def _patch(self, vs: dict[str, Any], block: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
        namespace, name = vs["metadata"]["namespace"], vs["metadata"]["name"]
        routes = _http(vs)
        # Istio refuses a fault beside a redirect or a direct response.
        hit = [i for i, route in enumerate(routes) if route.get("route")]
        if not dry_run:
            self._record(
                UndoAction(
                    kind="restore-virtual-service",
                    label=f"take the fault out of VirtualService {namespace}/{name}",
                    manual=(
                        f"kubectl -n {namespace} patch {PLURAL}.{GROUP} {name} --type=json "
                        f"-p '{json.dumps(_remove_faults(hit))}'"
                    ),
                    params={
                        "namespace": namespace,
                        "name": name,
                        "uid": vs["metadata"]["uid"],
                        "fault": json.dumps(block),
                        "httpBefore": json.dumps(routes),
                    },
                )
            )
        add = [{"op": "add", "path": f"/spec/http/{i}/fault", "value": block} for i in hit]
        if not self._objects.patch(vs, add, dry_run=dry_run):
            raise EngineError(
                f"{_name(vs)} changed while it was being checked; nothing was done to it"
            )
        return {
            "virtualService": name,
            "change": "patched",
            "routes": f"{len(hit)} of {len(routes)}",
        }

    def _record(self, action: UndoAction) -> None:
        record_undo(self._recorder, action)
        self._action = action

    # --- the end of the fault --------------------------------------------------------------------

    def fault_doubt(self, injection: Injection) -> str | None:
        """Why the fault may not have lasted, if it is no longer where it was put."""
        action = self._action
        if action is None:
            return None
        p = action.params
        what = f"VirtualService {p['namespace']}/{p['name']}"
        try:
            found = self._objects.read(p["namespace"], p["name"])
        except EngineError as exc:
            return f"could not check that the fault lasted: {exc}"
        if found is None:
            return f"{what} was gone before the fault window ended, so the fault ended early"
        faults = [route.get("fault") for route in _http(found)]
        if "fault" not in p:
            lasted = any(faults)
        else:
            before = json.loads(p["httpBefore"])
            want = sum(1 for route in before if route.get("route"))
            lasted = faults.count(json.loads(p["fault"])) >= want
        if lasted:
            return None
        return (
            f"the fault was taken out of {what} before the fault window ended, perhaps by a "
            "GitOps controller putting it back; pause that for the run"
        )

    def _undo(self, action: UndoAction) -> str:
        _, detail = self._undoers[action.kind](action)
        if self._undone_at is None:
            self._undone_at = self._clock()
        return detail

    def halt(self, injection: Injection) -> str:
        if self._action is None:
            return "nothing was changed"
        return self._undo(self._action)

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        action = self._action
        if action is None:
            return self._pods.restore(experiment, before)
        timeout = experiment.restore.timeout_seconds
        start = self._clock()
        while True:
            try:
                note = self._undo(action)
                break
            except EngineError as exc:
                waited = self._clock() - start
                if waited >= timeout:
                    return RestoreResult(
                        ok=False,
                        detail=f"the fault is still there after {waited:.1f}s: {exc}",
                        waited_seconds=waited,
                        manual_actions=[action.manual],
                    )
                self._sleep(min(RESTORE_POLL_SECONDS, timeout - waited))
        # The probes run right after this, and must not meet the last of the fault.
        undone_at = start if self._undone_at is None else self._undone_at
        self._sleep(max(0.0, undone_at + SETTLE_SECONDS - self._clock()))
        settled = self._clock() - start
        result = self._pods.restore(experiment, before)
        return result.model_copy(
            update={
                "detail": f"{note}; {result.detail}",
                "waited_seconds": result.waited_seconds + settled,
            }
        )


# --- undo, by the run itself or later from the fault ledger -----------------------------


def created_undoer(
    custom_objects: Any, *, request_timeout: float = DEFAULT_REQUEST_TIMEOUT
) -> Undo:
    """Delete the VirtualService a run created."""
    objects = _VirtualServices(custom_objects, request_timeout)

    def undo(action: UndoAction) -> tuple[str, str]:
        p = action.params
        what = f"VirtualService {p['namespace']}/{p['name']}"
        if objects.delete(p["namespace"], p["name"]):
            return "undone", f"deleted {what}"
        return "already-undone", f"{what} is already gone"

    return undo


def patched_undoer(
    custom_objects: Any, *, request_timeout: float = DEFAULT_REQUEST_TIMEOUT
) -> Undo:
    """Take a run's fault out of a VirtualService it did not create, and nothing else."""
    objects = _VirtualServices(custom_objects, request_timeout)

    def undo(action: UndoAction) -> tuple[str, str]:
        p = action.params
        what = f"VirtualService {p['namespace']}/{p['name']}"
        before, block = json.loads(p["httpBefore"]), json.loads(p["fault"])
        for _ in range(CONFLICT_TRIES):
            found = objects.read(p["namespace"], p["name"])
            if found is None:
                return "left-alone", f"{what} no longer exists"
            if found["metadata"]["uid"] != p["uid"]:
                return "left-alone", f"{what} was deleted and created again since the fault"
            routes = _http(found)
            if routes == before:
                return "already-undone", f"{what} has the routes it had before the fault"
            ours = [i for i, route in enumerate(routes) if route.get("fault") == block]
            if not ours:
                return "left-alone", f"{what} has changed since and no longer has the fault"
            if not objects.patch(found, _remove_faults(ours)):
                continue
            left = [
                {k: v for k, v in route.items() if k != "fault"} if i in ours else route
                for i, route in enumerate(routes)
            ]
            if left == before:
                return "undone", f"put the routes of {what} back as they were"
            return (
                "undone",
                f"took the fault out of {what}; its routes had changed since, and the rest was "
                "left as it is",
            )
        raise EngineError(f"{what} kept changing while its fault was being undone")

    return undo
