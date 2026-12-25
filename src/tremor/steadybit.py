"""``tremor steadybit``: lets Steadybit run approved experiments as a step of its own.

A Steadybit extension is an HTTP server that the Steadybit agent calls. This one offers one
action, "Run Tremor experiment", and the Experiments it can run as that action's targets
(ActionKit and DiscoveryKit, https://github.com/steadybit/action-kit). Each step is one
:class:`~tremor.resources.RunRequest`: start creates it, every status call is its heartbeat,
stop cancels it, and only the verdict ``held`` completes the step without an error. So the
extension can do no more than any other requester. It cannot approve or change a run.

It keeps nothing in memory. The agent hands back the step's state on every call, and the
request's name follows from the step's id, so a restart in the middle of a run is harmless and
a caller cannot name somebody else's request. If the agent dies, its calls stop, the heartbeat
with them, and the run restores and stops by itself.

Steadybit's platform is usually outside the company's network. It is told names, the kind of
fault, verdicts and refusals, never what a probe saw.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import re
import signal
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol, TypeGuard

from pydantic import ValidationError

from tremor.changewindow import seconds_needed
from tremor.controller import REQUEST_START_SECONDS, TERMINAL_PHASES
from tremor.engines.base import EngineError
from tremor.https import Certificate, tls_server
from tremor.listen import serve_background
from tremor.request_cli import ANSWER_GRACE_SECONDS, REQUEST_TIMEOUT, KubeRequests, api_reason
from tremor.resources import (
    DEFAULT_HEARTBEAT_SECONDS,
    EXPERIMENT_PLURAL,
    REQUESTED_BY_PATTERN,
    RUN_REQUEST_PLURAL,
    VERSION,
    ResourceError,
    api_group,
    run_request_manifest,
)
from tremor.runner import Verdict
from tremor.schema import Experiment, ExperimentLoadError, experiment_from_document

log = logging.getLogger("tremor.steadybit")

ACTION_PATH = "/actions/run"
DISCOVERY_PATH = "/discoveries/experiments"
TARGET_TYPE_PATH = "/target-types/experiment"
ATTRIBUTES_PATH = "/target-attributes"
#: Steadybit ignores a changed definition that keeps its version.
DEFINITION_VERSION = "1.0.0"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8085
MAX_BODY_BYTES = 1024 * 1024
CONNECTION_TIMEOUT_SECONDS = 30.0

STATUS_SECONDS = 5
DISCOVERY_SECONDS = 30
#: Added to an experiment's own time, for its Job to start and its baseline checks.
START_ALLOWANCE_SECONDS = 60
#: How long one stop call waits for the restore. The agent repeats a stop that fails.
STOP_WAIT_SECONDS = 8.0

EXPERIMENT = "tremor.experiment"
NAMESPACE = "tremor.namespace"
FAULT = "tremor.fault"
#: Steadybit's own names, so its environments and queries work on these targets too.
CLUSTER_NAME = "k8s.cluster-name"
TARGET_NAMESPACE = "k8s.namespace"

_NOT_READY = (
    "https://github.com/steadybit/discovery-kit/blob/main/docs/discovery-api.md#discovery-not-ready"
)
_ICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path d="M4.4 6.4L26.4 6.4L26.4 '
    "13L20 13L20 17.3L10.8 22.2L10.8 13L4.4 13ZM23.18 17.31L23.18 25.71L13.98 25.71L13.98 "
    '22.21Z" fill="currentColor"/></svg>'
)
_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
_REQUESTED_BY = re.compile(REQUESTED_BY_PATTERN)

Json = dict[str, Any]


class SteadybitConfigError(Exception):
    """The extension cannot be served safely as configured. Nothing was bound."""


class StepApi(Protocol):
    def list_experiments(self, namespace: str) -> list[Json]: ...

    def get_experiment(self, namespace: str, name: str) -> Json: ...

    def create(self, namespace: str, body: Json) -> Json: ...

    def get(self, namespace: str, name: str) -> Json: ...

    def patch(self, namespace: str, name: str, spec: Json) -> Json: ...


class _KubeStepApi(KubeRequests):
    def _read(self, namespace: str, plural: str, name: str) -> Json:
        return dict(
            self._custom.get_namespaced_custom_object(
                api_group(), VERSION, namespace, plural, name, _request_timeout=REQUEST_TIMEOUT
            )
        )

    def get(self, namespace: str, name: str) -> Json:
        return self._read(namespace, RUN_REQUEST_PLURAL, name)

    def get_experiment(self, namespace: str, name: str) -> Json:
        return self._read(namespace, EXPERIMENT_PLURAL, name)

    def list_experiments(self, namespace: str) -> list[Json]:
        found = self._custom.list_namespaced_custom_object(
            api_group(), VERSION, namespace, EXPERIMENT_PLURAL, _request_timeout=REQUEST_TIMEOUT
        )
        return list(found["items"])


class _BadCallError(Exception):
    """The call makes no sense, whatever the state of the cluster."""


@dataclass(frozen=True)
class _State:
    """What the agent keeps for a step between calls."""

    experiment: str
    requested_by: str
    longest_seconds: float
    started_at: float
    heard_at: float
    phase: str | None = None

    def to_json(self, **changes: Any) -> Json:
        return {
            "experiment": self.experiment,
            "requestedBy": self.requested_by,
            "longestSeconds": self.longest_seconds,
            "startedAt": self.started_at,
            "heardAt": self.heard_at,
            "phase": self.phase,
            **changes,
        }

    @classmethod
    def from_json(cls, body: Any) -> _State:
        state = body.get("state") if isinstance(body, dict) else None
        if not isinstance(state, dict):
            raise _BadCallError("the call has no state")
        longest, started, heard = (
            state.get(key) for key in ("longestSeconds", "startedAt", "heardAt")
        )
        if not (_is_number(longest) and _is_number(started) and _is_number(heard)):
            raise _BadCallError("the state is not one this extension made")
        phase, by = state.get("phase"), state.get("requestedBy")
        return cls(
            _experiment_name(state.get("experiment")),
            by if isinstance(by, str) and _REQUESTED_BY.fullmatch(by) else "steadybit",
            float(longest),
            float(started),
            float(heard),
            phase if isinstance(phase, str) else None,
        )


def _is_number(value: object) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _experiment_name(value: object) -> str:
    if not isinstance(value, str) or not _LABEL.fullmatch(value):
        raise _BadCallError("the call names no experiment")
    return value


def _request_name(body: Any, experiment: str) -> str:
    """The same for every call of one step, and different for every step."""
    try:
        execution = uuid.UUID(str(body["executionId"]))
    except (KeyError, TypeError, ValueError):
        raise _BadCallError("the call has no executionId") from None
    return f"{experiment[:30].rstrip('-')}-{execution.hex}"


def _requested_by(body: Json) -> str:
    context = body.get("executionContext")
    context = context if isinstance(context, dict) else {}
    parts = [str(context[k]) for k in ("experimentKey", "executionId") if context.get(k)]
    name = " ".join(["steadybit", "/".join(parts)]).strip()
    return name if _REQUESTED_BY.fullmatch(name) else "steadybit"


def _attribute(target: Any, key: str) -> str | None:
    attributes = target.get("attributes") if isinstance(target, dict) else None
    values = attributes.get(key) if isinstance(attributes, dict) else None
    return str(values[0]) if isinstance(values, list) and values else None


def _error(title: str, detail: str | None = None, *, status: str = "errored") -> Json:
    error = {"title": title, "status": status}
    return {"error": error if detail is None else {**error, "detail": detail}}


def _message(text: str, level: str = "info") -> Json:
    return {"messages": [{"message": text, "level": level}]}


def _http_status(exc: Exception) -> int | None:
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) else None


def _parse(obj: Json) -> Experiment | None:
    try:
        return experiment_from_document(obj)
    except (ExperimentLoadError, ValidationError):
        return None


def _outcome(experiment: str, status: Json) -> Json:
    """A finished request as the end of a step. Only ``passed`` ends it well."""
    run = f"run {status['runId']}" if status.get("runId") else "the run"
    if status.get("passed") is True:
        text = f"{experiment}: the hypothesis held ({run})"
        return {**_message(text), "summary": {"text": text, "level": "info"}}
    if status.get("phase") == "Refused":
        return _error(f"Tremor did not start {experiment}", str(status.get("message")))
    detail = f"{run} ended as {status.get('runStatus') or 'failed'}. Its report says more."
    if status.get("restoreOk") is False:
        detail = f"The target was not restored: check it now. {detail}"
    if status.get("verdict") == Verdict.REFUTED.value:
        return _error(f"{experiment}: the hypothesis was refuted", detail, status="failed")
    return _error(f"{experiment}: the run proved nothing", detail)


class Extension:
    """Answers the agent's calls. Holds no state of its own."""

    def __init__(
        self,
        api: StepApi,
        *,
        namespace: str,
        cluster_name: str,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api = api
        self._namespace = namespace
        self._cluster = cluster_name
        self._clock = clock
        self._sleep = sleep
        self._reads: dict[str, Callable[[], tuple[int, Json]]] = {
            "/": lambda: (200, self._index()),
            ACTION_PATH: lambda: (200, self._action()),
            DISCOVERY_PATH: lambda: (200, self._discovery()),
            f"{DISCOVERY_PATH}/targets": self._targets,
            TARGET_TYPE_PATH: lambda: (200, self._target_type()),
            ATTRIBUTES_PATH: lambda: (200, self._attributes()),
        }
        self._steps: dict[str, Callable[[Any], tuple[int, Json]]] = {
            f"{ACTION_PATH}/prepare": self._prepare,
            f"{ACTION_PATH}/start": self._start,
            f"{ACTION_PATH}/status": self._status,
            f"{ACTION_PATH}/stop": self._stop,
        }

    def answer(self, method: str, path: str, body: Any) -> tuple[int, Json]:
        """The HTTP status and JSON body for one call."""
        if path in self._reads:
            return self._reads[path]() if method == "GET" else (405, {"title": "use GET"})
        if path in self._steps:
            if method != "POST":
                return 405, {"title": "use POST"}
            try:
                return self._steps[path](body)
            except _BadCallError as exc:
                return 400, {"title": str(exc)}
        return 404, {"title": "not found"}

    # --- what there is ----------------------------------------------------------------

    def _index(self) -> Json:
        def ref(path: str) -> list[Json]:
            return [{"method": "GET", "path": path}]

        return {
            "actions": ref(ACTION_PATH),
            "discoveries": ref(DISCOVERY_PATH),
            "targetTypes": ref(TARGET_TYPE_PATH),
            "targetAttributes": ref(ATTRIBUTES_PATH),
            "targetEnrichmentRules": [],
        }

    @staticmethod
    def _definition(name: str) -> Json:
        icon = base64.b64encode(_ICON.encode()).decode()
        return {
            "id": f"{api_group()}.{name}",
            "version": DEFINITION_VERSION,
            "icon": f"data:image/svg+xml;base64,{icon}",
        }

    def _action(self) -> Json:
        return {
            **self._definition("run"),
            "label": "Run Tremor experiment",
            "description": "Runs a Tremor experiment that its approvers have signed for runs on "
            "demand. Tremor injects the fault, watches the steady state and restores the target. "
            "The step passes only if the hypothesis held.",
            "kind": "attack",
            "technology": "Tremor",
            "targetSelection": {
                "targetType": f"{api_group()}.experiment",
                "quantityRestriction": "exactly_one",
                "selectionTemplates": [
                    {
                        "label": "experiment",
                        "description": "Find an experiment by cluster and name.",
                        "query": f'{CLUSTER_NAME}="" AND {EXPERIMENT}=""',
                    }
                ],
            },
            "timeControl": "internal",
            "parameters": [
                {
                    "name": "duration",
                    "label": "Longest run",
                    "description": "Cancel the run if it takes longer than this. It has to cover "
                    "the experiment's duration, its restore timeout and a minute to start.",
                    "type": "duration",
                    "defaultValue": "10m",
                    "required": True,
                }
            ],
            "prepare": {"method": "POST", "path": f"{ACTION_PATH}/prepare"},
            "start": {"method": "POST", "path": f"{ACTION_PATH}/start"},
            "status": {
                "method": "POST",
                "path": f"{ACTION_PATH}/status",
                "callInterval": f"{STATUS_SECONDS}s",
            },
            "stop": {"method": "POST", "path": f"{ACTION_PATH}/stop"},
        }

    def _discovery(self) -> Json:
        return {
            "id": f"{api_group()}.experiments",
            "discover": {
                "method": "GET",
                "path": f"{DISCOVERY_PATH}/targets",
                "callInterval": f"{DISCOVERY_SECONDS}s",
            },
        }

    def _target_type(self) -> Json:
        columns = (EXPERIMENT, FAULT, TARGET_NAMESPACE, CLUSTER_NAME)
        return {
            **self._definition("experiment"),
            "label": {"one": "Tremor experiment", "other": "Tremor experiments"},
            "category": "Tremor",
            "table": {
                "columns": [{"attribute": name} for name in columns],
                "orderBy": [{"attribute": EXPERIMENT, "direction": "ASC"}],
            },
        }

    def _attributes(self) -> Json:
        labels = {
            EXPERIMENT: ("Tremor experiment", "Tremor experiments"),
            NAMESPACE: ("Tremor namespace", "Tremor namespaces"),
            FAULT: ("Tremor fault", "Tremor faults"),
        }
        return {
            "attributes": [
                {"attribute": name, "label": {"one": one, "other": other}}
                for name, (one, other) in labels.items()
            ]
        }

    def _targets(self) -> tuple[int, Json]:
        try:
            found = self._api.list_experiments(self._namespace)
        except Exception as exc:
            log.warning("cannot list experiments: %s", api_reason(exc))
            # An empty list would make Steadybit forget its targets.
            return 503, {
                "type": _NOT_READY,
                "title": "Discovery not ready",
                "detail": "Tremor's experiments cannot be read at the moment",
            }
        targets = []
        for obj in found:
            experiment = _parse(obj)
            # Running too, or a target would come and go with each of its runs.
            if experiment is None or _phase(obj) not in {"Ready", "Running"}:
                continue
            name = experiment.metadata.name
            attributes = {
                EXPERIMENT: [name],
                NAMESPACE: [self._namespace],
                FAULT: [experiment.fault.type],
                CLUSTER_NAME: [self._cluster],
                TARGET_NAMESPACE: [experiment.blast_radius.namespace],
            }
            targets.append(
                {
                    "id": f"{self._cluster}/{self._namespace}/{name}",
                    "label": name,
                    "targetType": f"{api_group()}.experiment",
                    "attributes": attributes,
                }
            )
        return 200, {"targets": targets}

    # --- one step ---------------------------------------------------------------------

    def _prepare(self, body: Any) -> tuple[int, Json]:
        """Refuse what cannot work while nothing has happened yet. Changes nothing."""
        if not isinstance(body, dict):
            raise _BadCallError("the call has no body")
        target = body.get("target")
        name = _experiment_name(_attribute(target, EXPERIMENT))
        _request_name(body, name)
        config = body.get("config")
        longest = config.get("duration") if isinstance(config, dict) else None
        if not _is_number(longest):
            raise _BadCallError("the step has no duration")
        seconds = float(longest) / 1000
        now = self._clock()
        state = _State(name, _requested_by(body), seconds, now, now)

        def refuse(detail: str) -> tuple[int, Json]:
            return 200, {
                "state": state.to_json(),
                **_error(f"Tremor cannot run {name}", detail),
            }

        for key, mine in ((CLUSTER_NAME, self._cluster), (NAMESPACE, self._namespace)):
            theirs = _attribute(target, key)
            if theirs != mine:
                return refuse(f"The target has {key} {theirs}, but this extension serves {mine}.")
        try:
            obj = self._api.get_experiment(self._namespace, name)
        except Exception as exc:
            return refuse(f"Its Experiment cannot be read: {api_reason(exc)}")
        experiment = _parse(obj)
        # The runner has the last word at the start. This is to say so early.
        if experiment is None or _phase(obj) not in {"Ready", "Running"}:
            return refuse(
                "Nobody has approved it for runs on demand, or that approval is used up or out "
                f"of date (its phase is {_phase(obj)})."
            )
        needed = seconds_needed(experiment) + START_ALLOWANCE_SECONDS
        if seconds < needed:
            return refuse(f"It can take {needed}s, so set the longest run to that or more.")
        return 200, {"state": state.to_json()}

    def _start(self, body: Any) -> tuple[int, Json]:
        state = _State.from_json(body)
        request = _request_name(body, state.experiment)
        now = self._clock()
        said = state.to_json(startedAt=now, heardAt=now)
        try:
            self._api.create(
                self._namespace,
                run_request_manifest(
                    state.experiment,
                    name=request,
                    namespace=self._namespace,
                    requested_by=state.requested_by,
                    heartbeat_seconds=DEFAULT_HEARTBEAT_SECONDS,
                ),
            )
        except Exception as exc:
            # 409: this step's own request, from a start whose answer got lost.
            if _http_status(exc) != 409:
                error = _error(f"Tremor was not asked to run {state.experiment}", api_reason(exc))
                return 200, {"state": said, **error}
        return 200, {"state": said, **_message(f"asked Tremor for a run: {request}")}

    def _status(self, body: Any) -> tuple[int, Json]:
        """Send a heartbeat, and pass on what the runner has said."""
        state = _State.from_json(body)
        request = _request_name(body, state.experiment)
        now = self._clock()

        def end(outcome: Json) -> tuple[int, Json]:
            return 200, {"completed": True, "state": state.to_json(heardAt=now), **outcome}

        try:
            status = self._patch(request, heartbeatAt=_timestamp())
        except Exception as exc:
            if _http_status(exc) == 404:
                return end(
                    _error(
                        "The run was stopped",
                        f"Its run request {request} was deleted, which cancels the run.",
                    )
                )
            if now - state.heard_at > DEFAULT_HEARTBEAT_SECONDS:
                return end(
                    _error(
                        "Lost contact with the cluster",
                        "The run stops and restores by itself. How it ended is not known here: "
                        f"see run request {request}.",
                    )
                )
            text = f"cannot reach the run request, trying again: {api_reason(exc)}"
            return 200, {"completed": False, "state": state.to_json(), **_message(text, "warn")}

        phase = status.get("phase")
        if phase in TERMINAL_PHASES:
            return end(_outcome(state.experiment, status))
        waited = now - state.started_at
        if waited > state.longest_seconds:
            self._cancel_quietly(request)
            limit = f"It took longer than the {state.longest_seconds:g}s this step allows."
            return end(_error(f"{state.experiment} was cancelled", limit))
        if phase is None and waited > REQUEST_START_SECONDS + ANSWER_GRACE_SECONDS:
            self._cancel_quietly(request)
            return end(_error("no runner answered", f"Is one running in {self._namespace}?"))
        news = _message(f"{state.experiment}: {phase}") if phase != state.phase else {}
        return 200, {
            "completed": False,
            "state": state.to_json(heardAt=now, phase=phase),
            **news,
        }

    def _stop(self, body: Any) -> tuple[int, Json]:
        """Cancel the run if it is not over. Called after every step, however it went."""
        state = _State.from_json(body)
        request = _request_name(body, state.experiment)
        until = self._clock() + STOP_WAIT_SECONDS
        try:
            status = self._api.get(self._namespace, request).get("status") or {}
            if status.get("phase") not in TERMINAL_PHASES:
                status = self._patch(request, cancel=True)
            while status.get("phase") not in {*TERMINAL_PHASES, None}:
                if self._clock() >= until:
                    # The agent repeats a stop that got an error status.
                    return 500, {
                        "title": f"Tremor is still stopping {state.experiment}",
                        "detail": f"The run is cancelled. See run request {request}.",
                    }
                self._sleep(1.0)
                status = self._api.get(self._namespace, request).get("status") or {}
        except Exception as exc:
            if _http_status(exc) == 404:
                return 200, {}
            return 500, {
                "title": f"Tremor could not be told to stop {state.experiment}",
                "detail": f"It stops by itself without heartbeats. {api_reason(exc)}",
            }
        # Without a phase no run was started, and a cancelled request never starts one.
        if status.get("restoreOk") is False:
            return 200, _error(
                f"{state.experiment}: the target was not restored", "Check the target now."
            )
        return 200, {}

    def _patch(self, request: str, **spec: Any) -> Json:
        return self._api.patch(self._namespace, request, spec).get("status") or {}

    def _cancel_quietly(self, request: str) -> None:
        """The agent calls stop next, which tries again and reports what goes wrong."""
        try:
            self._patch(request, cancel=True)
        except Exception as exc:
            log.warning("cannot cancel %s yet: %s", request, api_reason(exc))


def _phase(obj: Json) -> str | None:
    phase = (obj.get("status") or {}).get("phase")
    return str(phase) if phase else None


def _timestamp() -> str:
    at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    return at.replace("+00:00", "Z")


# --- the server -----------------------------------------------------------------------


@dataclass(frozen=True)
class ServerSettings:
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    tls_cert: str | None = None
    tls_key: str | None = None
    client_ca: str | None = None


def check_settings(settings: ServerSettings) -> None:
    """Whoever reaches the extension can spend approved runs, so it knows its callers."""
    from tremor.mcp_http import is_loopback

    tls = (settings.tls_cert, settings.tls_key, settings.client_ca)
    if any(tls) and not all(tls):
        raise SteadybitConfigError("give --tls-cert, --tls-key and --client-ca together")
    if not all(tls) and not is_loopback(settings.host):
        raise SteadybitConfigError(
            f"{settings.host} is not a loopback address, so callers have to prove who they are: "
            "give --tls-cert, --tls-key and --client-ca"
        )


def make_server(extension: Extension, settings: ServerSettings) -> ThreadingHTTPServer:
    """Check the settings, then bind. Call ``serve_forever`` on the result."""
    check_settings(settings)

    class _Handler(BaseHTTPRequestHandler):
        server_version = "tremor"
        sys_version = ""
        timeout = CONNECTION_TIMEOUT_SECONDS

        def _reply(self, status: int, body: Json) -> None:
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _answer(self, body: Any) -> None:
            path = self.path.split("?", 1)[0]
            try:
                status, answer = extension.answer(self.command, path, body)
            except Exception:
                log.exception("%s %s failed", self.command, path)
                status, answer = 500, {"title": "Tremor's extension failed: see its log"}
            self._reply(status, answer)

        def do_GET(self) -> None:
            self._answer(None)

        def do_POST(self) -> None:
            length = self.headers.get("Content-Length", "")
            if not length.isdigit() or int(length) > MAX_BODY_BYTES:
                self.close_connection = True
                self._reply(413 if length.isdigit() else 411, {"title": "bad Content-Length"})
                return
            try:
                body = json.loads(self.rfile.read(int(length)))
            except (ValueError, RecursionError):
                self._reply(400, {"title": "the body is not JSON"})
                return
            self._answer(body)

        def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
            """Two lines a second for each step would hide the ones that matter."""

    certificate = None
    if settings.tls_cert and settings.tls_key:
        try:
            certificate = Certificate(settings.tls_cert, settings.tls_key, settings.client_ca)
        except OSError as exc:  # ssl.SSLError is one
            raise SteadybitConfigError(f"cannot load the TLS files: {exc}") from exc
    return tls_server(_Handler, settings.host, settings.port, certificate)


class _HealthHandler(BaseHTTPRequestHandler):
    """For the kubelet, which has no client certificate. Says only that the process serves."""

    timeout = CONNECTION_TIMEOUT_SECONDS

    def do_GET(self) -> None:
        self.send_response(200 if self.path in {"/livez", "/readyz"} else 404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        pass


def build_api(context: str | None) -> StepApi:
    from tremor.kube import api_client

    return _KubeStepApi(api_client(context))


def cmd_steadybit(args: argparse.Namespace) -> int:
    from tremor import cli
    from tremor.toolconfig import ToolConfigError, load_tool_config

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = ServerSettings(args.host, args.port, args.tls_cert, args.tls_key, args.client_ca)
    try:
        namespace = args.namespace or cli.default_ledger_namespace(load_tool_config())
        extension = Extension(
            build_api(args.context), namespace=namespace, cluster_name=args.cluster_name
        )
        server = make_server(extension, settings)
        health = None
        if args.health_port is not None:
            health = serve_background(_HealthHandler, args.health_port, name="tremor-health")
    except (SteadybitConfigError, ToolConfigError, ResourceError, EngineError, OSError) as exc:
        print(f"steadybit: {exc}", file=sys.stderr)
        return 2
    scheme = "https" if settings.tls_cert else "http"
    port = int(server.server_address[1])
    print(f"serving {namespace} to Steadybit on {scheme}, port {port}", file=sys.stderr, flush=True)
    try:
        # As PID 1 in a pod, SIGTERM is ignored unless something handles it.
        signal.signal(signal.SIGTERM, signal.default_int_handler)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if health is not None:
            health.server_close()
    return 0


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "steadybit",
        help="serve a Steadybit extension that runs experiments approved for runs on demand",
    )
    p.add_argument(
        "--cluster-name",
        required=True,
        help="this cluster's name in Steadybit, as in global.clusterName of its agent's chart",
    )
    p.add_argument("--context", help="kubeconfig context (default: the pod's own cluster)")
    p.add_argument("--namespace", help="the runner's namespace")
    p.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help="address to bind (default: %(default)s). Others need the three TLS options",
    )
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help="default: %(default)s")
    p.add_argument("--tls-cert", metavar="PEM", help="the extension's certificate chain")
    p.add_argument("--tls-key", metavar="PEM", help="its private key")
    p.add_argument(
        "--client-ca",
        metavar="PEM",
        help="the authority that signed the Steadybit agent's client certificate. Nobody else "
        "gets an answer",
    )
    p.add_argument(
        "--health-port",
        type=int,
        help="also answer /livez and /readyz on this port, on every address, for Kubernetes",
    )
    p.set_defaults(func=cmd_steadybit)
