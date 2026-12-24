"""Engine that triggers faults through LitmusChaos.

Tremor picks the pods, creates a ``ChaosEngine`` (``litmuschaos.io/v1alpha1``) that names
them, waits until Litmus reports each one hit, and deletes it on halt or restore. No Litmus
control plane, probe or workflow is involved: it needs the operator and the
``ChaosExperiment`` definitions installed in one namespace, and nothing else.

The ``ChaosEngine`` lives in Litmus's namespace and not in the target's, because Litmus runs
its privileged helper pods next to it. The target namespace can then keep a strict Pod
Security level.

How the fault is taken back, from Litmus's source (3.31 and 3.33):

- Deleting a ``ChaosEngine`` makes the operator stop the helper pods, which revert the fault
  as they are told to stop. With ``terminationGracePeriodSeconds`` left out they are killed
  at once and the fault stays, so Tremor always sets it.
- The operator lets go of the ``ChaosEngine`` once those pods are gone, whether or not they
  managed to revert. What each pod's state is stays in a ``ChaosResult``. Tremor reads that,
  and reports a pod that is not marked reverted instead of assuming it is clean.

See :mod:`tremor.engines.litmus_faults` for what each fault becomes.
"""

from __future__ import annotations

import json
import random
import secrets
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from tremor.engines.api_server import api_server_targets, check_webhooks
from tremor.engines.base import (
    LITMUS_ENGINE,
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
from tremor.engines.litmus_faults import (
    LitmusFault,
    check_supported,
    destinations,
    litmus_fault,
)
from tremor.engines.pod_checks import (
    choose_container,
    network_peer,
    not_restarted,
    peer_pods,
    restart_counts,
)
from tremor.schema import ContainerKillFault, Experiment
from tremor.toolconfig import LitmusConfig

GROUP = "litmuschaos.io"
VERSION = "v1alpha1"
ENGINES = "chaosengines"
EXPERIMENTS = "chaosexperiments"
RESULTS = "chaosresults"
UNDO_KIND = "delete-chaos-engine"

#: Seconds for Litmus to start three pods one after another, perhaps pulling their images.
DEFAULT_READY_TIMEOUT = 180.0
#: How long Litmus's helper gets to revert the fault when it is stopped. It takes about 3.
_REVERT_SECONDS = 30
#: Seconds for the operator to stop those pods and let go of the ChaosEngine.
DEFAULT_GONE_TIMEOUT = 90.0
_POLL_SECONDS = 1.0
#: How long after the run should be over Litmus ends a lasting fault by itself, in case
#: Tremor died. Slow probes can stretch a run, so this errs on the long side.
_BACKSTOP_SECONDS = 120
#: Litmus notes a pod's state in an annotation named after it.
_MAX_POD_NAME = 63

_INJECTED, _REVERTED, _KILLED = "injected", "reverted", "targeted"


@dataclass(frozen=True)
class _Victims:
    """The pods one ChaosEngine hits, as they were before the fault."""

    namespace: str
    #: Pod names and UIDs.
    pods: dict[str, str]
    #: The container a fault is in, and how often it had restarted. Such a fault ends with
    #: its container. A network fault has none, and outlives the containers of its pod.
    container: str | None = None
    restarts: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class _Part:
    """One ChaosEngine: what Litmus does to one set of pods. Peers are a second set."""

    name: str
    fault: LitmusFault
    victims: _Victims

    @property
    def pods(self) -> list[str]:
        return sorted(self.victims.pods)

    @property
    def result(self) -> str:
        return _result_name(self.name, self.fault.experiment)


def _result_name(engine: str, experiment: str) -> str:
    return f"{engine}-{experiment}"


def _states(result: dict[str, Any] | None) -> dict[str, str]:
    """What Litmus last said of each pod. Notes move from annotations to the history when
    the experiment ends, so an annotation is the newer of the two."""
    if result is None:
        return {}
    history = (result.get("status") or {}).get("history") or {}
    states = {str(t["name"]): str(t.get("chaosStatus")) for t in history.get("targets") or []}
    for key, value in ((result.get("metadata") or {}).get("annotations") or {}).items():
        kind, _, name = key.partition("/")
        if kind == "pod":
            states[name] = str(value)
    return states


def _over(engine: dict[str, Any], result: dict[str, Any] | None) -> str | None:
    """Why the experiment has ended, in Litmus's words, or None while it has not."""
    status = (result or {}).get("status", {}).get("experimentStatus") or {}
    ended = (engine.get("status") or {}).get("engineStatus") in ("completed", "stopped")
    if not ended and status.get("phase") not in ("Error", "Stopped"):
        return None
    reason = (status.get("errorOutput") or {}).get("reason")
    if reason:
        return str(reason)
    runs = (engine.get("status") or {}).get("experiments") or []
    said = [str(run["status"]) for run in runs if run.get("status")]
    return f"it ended early ({', '.join(said) or status.get('phase') or 'no reason given'})"


class _Litmus:
    """Litmus's resources in the namespace it is installed in."""

    def __init__(
        self,
        custom_objects: Any,
        namespace: str,
        *,
        request_timeout: float,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
    ) -> None:
        self._custom = custom_objects
        self.namespace = namespace
        self._timeout = request_timeout
        self._sleep = sleep
        self._clock = clock

    def get(self, plural: str, name: str) -> dict[str, Any] | None:
        try:
            found: dict[str, Any] = self._custom.get_namespaced_custom_object(
                GROUP, VERSION, self.namespace, plural, name, _request_timeout=self._timeout
            )
        except Exception as exc:
            if is_not_found(exc):
                return None
            raise EngineError(f"reading {plural} {name!r} failed: {describe_error(exc)}") from exc
        return found

    def create(self, body: dict[str, Any]) -> None:
        self._custom.create_namespaced_custom_object(
            GROUP, VERSION, self.namespace, ENGINES, body, _request_timeout=self._timeout
        )

    def delete(self, plural: str, name: str) -> bool:
        """Ask for deletion. False if it was already gone."""
        try:
            self._custom.delete_namespaced_custom_object(
                GROUP, VERSION, self.namespace, plural, name, _request_timeout=self._timeout
            )
        except Exception as exc:
            if is_not_found(exc):
                return False
            raise EngineError(f"deleting {plural} {name!r} failed: {describe_error(exc)}") from exc
        return True

    def wait_gone(self, engine: str, timeout: float) -> None:
        start = self._clock()
        while self.get(ENGINES, engine) is not None:
            waited = self._clock() - start
            if waited >= timeout:
                raise EngineError(
                    f"ChaosEngine {self.namespace}/{engine} is still there after {timeout:.0f}s, "
                    "so the fault may still be on; check that Litmus's operator is running"
                )
            self._sleep(min(_POLL_SECONDS, timeout - waited))


def _confirm_clean(
    core_v1: Any,
    litmus: _Litmus,
    result_name: str,
    victims: _Victims,
    *,
    request_timeout: float,
) -> bool:
    """Check that Litmus reverted every pod, then drop its ChaosResult.

    False if there was no ChaosResult, which means the experiment never got going or this
    was done before. Raises :class:`EngineError` naming the pods it may have left a fault in.
    """
    result = litmus.get(RESULTS, result_name)
    if result is None:
        return False
    left = [
        name
        for name, state in sorted(_states(result).items())
        if state == _INJECTED and _still_there(core_v1, victims, name, request_timeout)
    ]
    if left:
        raise EngineError(
            f"Litmus did not confirm that {', '.join(left)} is clean again; the fault lives in "
            f"the pod, so deleting it in namespace {victims.namespace} also ends the fault"
        )
    litmus.delete(RESULTS, result_name)
    return True


def _still_there(core_v1: Any, victims: _Victims, name: str, timeout: float) -> bool:
    """Whether what was hit still exists. A pod that took the name is another pod."""
    try:
        pod = core_v1.read_namespaced_pod(name, victims.namespace, _request_timeout=timeout)
    except Exception as exc:
        if is_not_found(exc):
            return False
        raise EngineError(
            f"reading pod {victims.namespace}/{name} failed: {describe_error(exc)}"
        ) from exc
    if pod.metadata.uid != victims.pods.get(name, pod.metadata.uid):
        return False
    return not _restarted(pod, victims)


def _restarted(pod: Any, victims: _Victims) -> bool:
    if victims.container is None:
        return False
    name = pod.metadata.name
    now = restart_counts([pod], victims.container)
    return now.get(name, 0) > victims.restarts.get(name, 0)


def chaos_engine_undoer(
    core_v1: Any,
    custom_objects: Any,
    *,
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
    gone_timeout: float = DEFAULT_GONE_TIMEOUT,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[UndoAction], tuple[str, str]]:
    """Undo a ``delete-chaos-engine`` step, and check with Litmus that the fault went."""

    def undo(action: UndoAction) -> tuple[str, str]:
        p = action.params
        litmus = _Litmus(
            custom_objects,
            p["namespace"],
            request_timeout=request_timeout,
            sleep=sleep,
            clock=clock,
        )
        what = f"ChaosEngine {p['namespace']}/{p['name']}"
        deleted = litmus.delete(ENGINES, p["name"])
        if deleted:
            litmus.wait_gone(p["name"], gone_timeout)
        confirmed = _confirm_clean(
            core_v1,
            litmus,
            _result_name(p["name"], p["experiment"]),
            _Victims(
                namespace=p["targetNamespace"],
                pods=json.loads(p["pods"]),
                container=p.get("container"),
                restarts=json.loads(p.get("restarts", "{}")),
            ),
            request_timeout=request_timeout,
        )
        if deleted or confirmed:
            return "undone", f"deleted {what}; Litmus has taken the fault back"
        return "already-undone", f"{what} is already gone"

    return undo


class LitmusEngine:
    name = LITMUS_ENGINE

    def __init__(
        self,
        core_v1: Any,
        custom_objects: Any,
        settings: LitmusConfig,
        rng: random.Random | None = None,
        *,
        apps_v1: Any = None,
        policy_v1: Any = None,
        discovery_v1: Any = None,
        admission_v1: Any = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        ready_timeout: float = DEFAULT_READY_TIMEOUT,
        gone_timeout: float = DEFAULT_GONE_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api = core_v1
        self._discovery = discovery_v1
        self._admission = admission_v1
        self._settings = settings
        self._timeout = request_timeout
        self._ready_timeout = ready_timeout
        self._gone_timeout = gone_timeout
        self._sleep = sleep
        self._clock = clock
        self._litmus = _Litmus(
            custom_objects,
            settings.namespace,
            request_timeout=request_timeout,
            sleep=sleep,
            clock=clock,
        )
        self._native = KubernetesEngine(
            core_v1,
            rng,
            apps_v1=apps_v1,
            policy_v1=policy_v1,
            request_timeout=request_timeout,
            sleep=sleep,
            clock=clock,
        )
        #: What this run may have created and not yet confirmed clean, by ChaosEngine name.
        self._active: dict[str, _Part] = {}
        #: Restart count of the container in each target before the fault.
        self._restarts: dict[str, int] = {}
        self._recorder: UndoRecorder | None = None
        self._run_id: str | None = None
        self._stop_check: StopCheck | None = None

    def set_stop_check(self, check: StopCheck | None) -> None:
        self._stop_check = check

    def set_undo_recorder(self, recorder: UndoRecorder | None, run_id: str) -> None:
        self._recorder = recorder
        self._run_id = run_id

    @classmethod
    def from_kubeconfig(
        cls, context: str | None = None, *, settings: LitmusConfig | None = None
    ) -> LitmusEngine:
        from kubernetes import client

        from tremor.kube import load_config

        load_config(context)
        return cls(
            core_v1=client.CoreV1Api(),
            custom_objects=client.CustomObjectsApi(),
            settings=settings or LitmusConfig(),
            apps_v1=client.AppsV1Api(),
            policy_v1=client.PolicyV1Api(),
            discovery_v1=client.DiscoveryV1Api(),
            admission_v1=client.AdmissionregistrationV1Api(),
        )

    def snapshot(self, experiment: Experiment) -> TargetSnapshot:
        return self._native.snapshot(experiment)

    # --- injection ----------------------------------------------------------------

    def inject(self, experiment: Experiment, *, dry_run: bool = False) -> Injection:
        check_supported(experiment)
        namespace = experiment.blast_radius.namespace
        if namespace == self._litmus.namespace:
            raise EngineError(
                f"namespace {namespace!r} is where Litmus runs, which is needed to undo the fault"
            )
        eligible = self._native.eligible(experiment)
        targets = self._native.choose(experiment, eligible)
        peers = peer_pods(self._native, experiment, eligible)
        container = choose_container(experiment.fault, eligible)
        _check_names([*targets, *(p.metadata.name for p in peers)])
        details = self._native.targeting_details(experiment, eligible)
        if container is not None:
            details["container"] = container
        if peers:
            details["peers"] = [p.metadata.name for p in peers]
        addresses = self._addresses(experiment, eligible)
        peer = network_peer(experiment)
        if peer is not None and peer.api_server:
            details["apiServer"] = addresses
        chosen = [p for p in eligible if p.metadata.name in targets]
        parts = self._parts(experiment, chosen, peers, addresses, container)
        self._check_installed(parts[0].fault.experiment)
        if dry_run:
            return Injection(
                engine=self.name,
                fault_type=experiment.fault.type,
                targets=targets,
                started_at=datetime.now(timezone.utc),
                dry_run=True,
                details=details,
            )

        self._restarts = parts[0].victims.restarts
        for part in parts:
            record_undo(self._recorder, self._undo_action(part))
        for part in parts:
            self._create(experiment, part)
        # Restore takes back whatever got in if this fails.
        for part in parts:
            self._wait_hit(part, kills=isinstance(experiment.fault, ContainerKillFault))
        return Injection(
            engine=self.name,
            fault_type=experiment.fault.type,
            targets=targets,
            # Litmus takes a while to get going, so this is when the fault was seen to be on.
            started_at=datetime.now(timezone.utc),
            dry_run=False,
            details={
                **details,
                "chaosObject": parts[0].name,
                "chaosKind": "ChaosEngine",
                "namespace": self._litmus.namespace,
                "litmusExperiment": parts[0].fault.experiment,
            },
        )

    def _addresses(self, experiment: Experiment, eligible: list[Any]) -> list[str]:
        """The addresses at the other end of a network fault, if it names any."""
        peer = network_peer(experiment)
        if peer is None:
            return []
        if not peer.api_server:
            return list(peer.cidrs or [])
        namespace = experiment.blast_radius.namespace
        check_webhooks(self._api, self._admission, namespace, eligible, timeout=self._timeout)
        return api_server_targets(self._api, self._discovery, eligible, timeout=self._timeout)

    def _parts(
        self,
        experiment: Experiment,
        targets: list[Any],
        peers: list[Any],
        addresses: list[str],
        container: str | None,
    ) -> list[_Part]:
        backstop = experiment.duration_seconds + int(self._ready_timeout) + _BACKSTOP_SECONDS
        fault = litmus_fault(experiment, container=container, seconds=backstop)
        name = f"tremor-{experiment.metadata.name[:40]}-{secrets.token_hex(3)}"
        if not peers:
            if addresses:
                fault = _towards(fault, addresses)
            return [_Part(name, fault, _victims(targets, container))]
        return [
            _Part(name, _towards(fault, _ips(peers)), _victims(targets)),
            _Part(f"{name}-peer", _towards(fault, _ips(targets)), _victims(peers)),
        ]

    def _check_installed(self, experiment: str) -> None:
        if self._litmus.get(EXPERIMENTS, experiment) is None:
            raise EngineError(
                f"there is no ChaosExperiment {experiment} in namespace "
                f"{self._litmus.namespace!r}; install LitmusChaos and its Kubernetes experiments "
                "there, or set litmus.namespace in the tool config (docs/litmus.md says which "
                "definitions Litmus's own chart leaves out)"
            )

    def _undo_action(self, part: _Part) -> UndoAction:
        namespace, victims = self._litmus.namespace, part.victims
        hit = {"targetNamespace": victims.namespace, "pods": _json(victims.pods)}
        if victims.container is not None:
            hit |= {"container": victims.container, "restarts": _json(victims.restarts)}
        return UndoAction(
            kind=UNDO_KIND,
            label=f"delete ChaosEngine {namespace}/{part.name}",
            manual=f"kubectl -n {namespace} delete {ENGINES}.{GROUP} {part.name}",
            params={
                "namespace": namespace,
                "name": part.name,
                "experiment": part.fault.experiment,
                **hit,
            },
        )

    def _create(self, experiment: Experiment, part: _Part) -> None:
        labels = {
            "app.kubernetes.io/managed-by": "tremor",
            "tremor.dev/experiment": experiment.metadata.name,
        }
        if self._run_id is not None:
            labels[RUN_ID_LABEL] = self._run_id
        env = [{"name": name, "value": value} for name, value in part.fault.env.items()]
        body = {
            "apiVersion": f"{GROUP}/{VERSION}",
            "kind": "ChaosEngine",
            "metadata": {
                "name": part.name,
                "namespace": self._litmus.namespace,
                "labels": labels,
            },
            "spec": {
                "engineState": "active",
                "chaosServiceAccount": self._settings.service_account,
                "terminationGracePeriodSeconds": _REVERT_SECONDS,
                "jobCleanUpPolicy": "delete",
                # Whether the target is healthy is for Tremor's probes to say.
                "defaultHealthCheck": False,
                "selectors": {
                    "pods": [{"namespace": part.victims.namespace, "names": ",".join(part.pods)}]
                },
                "experiments": [
                    {"name": part.fault.experiment, "spec": {"components": {"env": env}}}
                ],
            },
        }
        # Before the call: if it times out or is interrupted, the object may exist anyway.
        self._active[part.name] = part
        try:
            self._litmus.create(body)
        except Exception as exc:
            if was_refused(exc):
                del self._active[part.name]
            raise EngineError(
                f"creating ChaosEngine {part.name!r} failed: {describe_error(exc)}"
            ) from exc

    def _wait_hit(self, part: _Part, *, kills: bool) -> None:
        """Wait until Litmus has noted for every pod that the fault is in it."""
        # A fault can be over by the time it is looked for: see fault_doubt.
        want = (_KILLED,) if kills else (_INJECTED, _REVERTED)
        start = self._clock()
        while True:
            if self._stop_check is not None:
                self._stop_check()
            # In this order: the result of an experiment that is over no longer changes.
            engine = self._litmus.get(ENGINES, part.name)
            result = self._litmus.get(RESULTS, part.result)
            states = _states(result)
            missing = [name for name in part.pods if states.get(name) not in want]
            if not missing:
                return
            if engine is None:
                raise EngineError(f"ChaosEngine {part.name!r} was deleted by something else")
            why = _over(engine, result)
            if why is not None:
                raise EngineError(f"Litmus did not inject {part.fault.experiment}: {why}")
            waited = self._clock() - start
            if waited >= self._ready_timeout:
                raise EngineError(
                    f"{part.fault.experiment} not injected after {waited:.0f}s in "
                    f"{', '.join(missing)}; check Litmus's operator and the pods it started in "
                    f"namespace {self._litmus.namespace!r}, and that service account "
                    f"{self._settings.service_account!r} is there"
                )
            self._sleep(min(_POLL_SECONDS, self._ready_timeout - waited))

    def fault_doubt(self, injection: Injection) -> str | None:
        """Litmus ends an experiment whose helper pod dies, for example with its node."""
        if self._restarts and injection.fault_type == "container-kill":
            return None
        try:
            ended = [
                name
                for part in self._active.values()
                for states in [_states(self._litmus.get(RESULTS, part.result))]
                for name in part.pods
                if states.get(name) != _INJECTED and not self._was_restarted(part.victims, name)
            ]
        except EngineError as exc:
            return f"could not check that the fault lasted: {exc}"
        if ended:
            return f"Litmus ended the fault before the run was over in {', '.join(ended)}"
        return None

    def _was_restarted(self, victims: _Victims, name: str) -> bool:
        """Whether the stressed container was killed, and the stress in it with it."""
        if victims.container is None:
            return False
        try:
            pod = self._api.read_namespaced_pod(
                name, victims.namespace, _request_timeout=self._timeout
            )
        except Exception as exc:
            raise EngineError(f"reading pod {name!r} failed: {describe_error(exc)}") from exc
        return _restarted(pod, victims)

    # --- cleanup ------------------------------------------------------------------

    def halt(self, injection: Injection) -> str:
        deleted = [name for name in self._active if self._litmus.delete(ENGINES, name)]
        if not deleted:
            return "ChaosEngine already deleted"
        effect = (
            "the kubelet restarts killed containers"
            if injection.fault_type == "container-kill"
            else "Litmus takes the fault out of the pods"
        )
        return f"deleted ChaosEngine {', '.join(deleted)}; {effect}"

    def restore(self, experiment: Experiment, before: TargetSnapshot | None) -> RestoreResult:
        problems = self._take_back()
        killed = self._restarts if isinstance(experiment.fault, ContainerKillFault) else {}
        result = self._native.restore(
            experiment, before, outstanding=lambda: not_restarted(self._native, experiment, killed)
        )
        if not problems:
            return result
        return RestoreResult(
            ok=False,
            detail=f"{result.detail}; cleanup incomplete: {'; '.join(problems)}",
            waited_seconds=result.waited_seconds,
        )

    def _take_back(self) -> list[str]:
        """End every fault this run may have started. Returns what went wrong."""
        problems: list[str] = []
        asked: list[_Part] = []
        for part in self._active.values():
            try:
                self._litmus.delete(ENGINES, part.name)
                asked.append(part)
            except EngineError as exc:
                problems.append(str(exc))
        for part in asked:
            try:
                self._litmus.wait_gone(part.name, self._gone_timeout)
                _confirm_clean(
                    self._api,
                    self._litmus,
                    part.result,
                    part.victims,
                    request_timeout=self._timeout,
                )
                del self._active[part.name]
            except EngineError as exc:
                problems.append(str(exc))
        return problems


def _check_names(names: Iterable[str]) -> None:
    for name in names:
        if len(name) > _MAX_POD_NAME:
            raise EngineError(
                f"pod {name} has a name longer than {_MAX_POD_NAME} characters, so Litmus could "
                "not note whether the fault is in it"
            )


def _victims(pods: list[Any], container: str | None = None) -> _Victims:
    counts = restart_counts(pods, container) if container is not None else {}
    return _Victims(
        namespace=pods[0].metadata.namespace,
        pods={p.metadata.name: str(p.metadata.uid) for p in pods},
        container=container,
        restarts={p.metadata.name: counts.get(p.metadata.name, 0) for p in pods}
        if container is not None
        else {},
    )


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True)


def _ips(pods: list[Any]) -> list[str]:
    for pod in pods:
        if not pod.status.pod_ip or ":" in pod.status.pod_ip:
            raise EngineError(
                f"pod {pod.metadata.name} has no IPv4 address, the only kind Litmus can match"
            )
    return [pod.status.pod_ip for pod in pods]


def _towards(fault: LitmusFault, addresses: Iterable[str]) -> LitmusFault:
    """The same fault, on traffic to ``addresses`` only."""
    return LitmusFault(fault.experiment, {**fault.env, "DESTINATION_IPS": destinations(addresses)})
