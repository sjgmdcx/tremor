"""``tremor request``: ask the in-cluster runner for a run and wait for its verdict.

This is what another platform's step runs, and an example for those that talk to the
Kubernetes API themselves. It creates an ``ExperimentRunRequest``, updates its heartbeat for as
long as it lives, and ends with the run:

- exit code 0: the hypothesis held. Nothing else is a pass.
- exit code 1: it was refuted, or the run proved nothing, or how it ended is not known.
- exit code 2: refused, or the request could not be made. Nothing was injected.

Stopped by SIGTERM or Ctrl-C, it cancels the request and waits a little for the restore. Killed
outright, it stops beating, and the run stops by itself.

``--platform`` adds what one particular chaos platform needs, see :mod:`tremor.platform_step`.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime, timezone
from typing import Any, Protocol

from tremor.controller import REQUEST_START_SECONDS, TERMINAL_PHASES
from tremor.engines.base import EngineError
from tremor.platform_step import (
    PLATFORMS,
    AlreadyAsked,
    Outcome,
    Platform,
    PlatformError,
    build_platform,
)
from tremor.resources import (
    DEFAULT_HEARTBEAT_SECONDS,
    RUN_REQUEST_PLURAL,
    VERSION,
    api_group,
    run_request_manifest,
)

EXIT_PASSED = 0
EXIT_NOT_PASSED = 1
EXIT_REFUSED = 2

#: At most this long between heartbeats, and at least four in every window.
BEAT_SECONDS = 5.0
#: Added to the time a runner has to start a run, for its own poll and the write.
ANSWER_GRACE_SECONDS = 60
#: How long a cancelled run is watched. A pod usually gets 30 seconds to stop.
CANCEL_WAIT_SECONDS = 20.0
REQUEST_TIMEOUT = 5.0


class RequestsApi(Protocol):
    def create(self, namespace: str, body: dict[str, Any]) -> dict[str, Any]: ...

    def patch(self, namespace: str, name: str, spec: dict[str, Any]) -> dict[str, Any]:
        """Change the request's spec and return the request, with its status."""
        ...


class KubeRequests:
    def __init__(self, api_client: Any) -> None:
        from kubernetes import client

        self._custom: Any = client.CustomObjectsApi(api_client)

    def create(self, namespace: str, body: dict[str, Any]) -> dict[str, Any]:
        return dict(
            self._custom.create_namespaced_custom_object(
                api_group(),
                VERSION,
                namespace,
                RUN_REQUEST_PLURAL,
                body,
                _request_timeout=REQUEST_TIMEOUT,
            )
        )

    def patch(self, namespace: str, name: str, spec: dict[str, Any]) -> dict[str, Any]:
        return dict(
            self._custom.patch_namespaced_custom_object(
                api_group(),
                VERSION,
                namespace,
                RUN_REQUEST_PLURAL,
                name,
                {"spec": spec},
                _content_type="application/merge-patch+json",
                _request_timeout=REQUEST_TIMEOUT,
            )
        )


def build_api(context: str | None) -> RequestsApi:
    from tremor.kube import api_client

    return KubeRequests(api_client(context))


class _GaveUp(Exception):
    """There is no answer to wait for. The message says why."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


class _StopAsked(Exception):
    """The platform no longer wants the run. The message says how that is known."""


def api_reason(exc: Exception) -> str:
    """The API server's own words where it gave any, without the headers around them."""
    try:
        said = json.loads(getattr(exc, "body", None) or "")["message"]
    except (ValueError, KeyError, TypeError):
        return str(exc)
    return f"{said} (HTTP {getattr(exc, 'status', '?')})"


class _Step:
    """One request, from its creation to its answer."""

    def __init__(
        self, api: RequestsApi, namespace: str, name: str, window: int, platform: Platform
    ) -> None:
        from tremor import cli

        self._api = api
        self._namespace = namespace
        self._name = name
        self._window = window
        self._platform = platform
        self._every = min(BEAT_SECONDS, window / 4)
        self._sleep = cli._sleep
        self._clock = cli._clock
        self._heard_at = self._clock()
        self._phase: str | None = None
        self.status: dict[str, Any] = {}

    def _beat(self, **spec: Any) -> bool:
        """Send a heartbeat and read the status that comes back. True once it is final."""
        at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        try:
            request = self._api.patch(
                self._namespace, self._name, {"heartbeatAt": at.replace("+00:00", "Z"), **spec}
            )
        except Exception as exc:
            if getattr(exc, "status", None) == 404:
                raise _GaveUp(
                    f"run request {self._name} was deleted, which cancels its run", EXIT_NOT_PASSED
                ) from exc
            if self._clock() - self._heard_at > self._window:
                raise _GaveUp(
                    f"lost contact with the cluster for {self._window}s, so the run was told to "
                    f"stop and how it ended is not known here: {api_reason(exc)}",
                    EXIT_NOT_PASSED,
                ) from exc
            say(f"cannot reach the run request, trying again: {api_reason(exc)}")
            return False
        self._heard_at = self._clock()
        self.status = request.get("status") or {}
        phase = self.status.get("phase")
        if phase != self._phase:
            self._phase = phase
            say(f"{self._name}: {phase}")
        return phase in TERMINAL_PHASES

    def follow(self) -> None:
        """Keep the request alive until it is answered.

        Raises :class:`_GaveUp`, or :class:`_StopAsked` if the platform wants it to stop.
        """
        asked_at = self._clock()
        while not self._beat():
            if reason := self._platform.stop_reason():
                raise _StopAsked(reason)
            waited = self._clock() - asked_at
            if self._phase is None and waited > REQUEST_START_SECONDS + ANSWER_GRACE_SECONDS:
                self.cancel(wait=0)
                raise _GaveUp(
                    f"no runner answered in {waited:.0f}s. Is one running in {self._namespace}?",
                    EXIT_REFUSED,
                )
            self._sleep(self._every)

    def cancel(self, wait: float = CANCEL_WAIT_SECONDS) -> bool:
        """Cancel the run. True if it was seen to stop within ``wait`` seconds."""
        until = self._clock() + wait
        while not self._beat(cancel=True):
            if self._clock() >= until:
                return False
            self._sleep(1.0)
        return True


def cmd_request(args: argparse.Namespace) -> int:
    from tremor import cli
    from tremor.runner import handle_sigterm
    from tremor.toolconfig import ToolConfigError, load_tool_config

    try:
        namespace = args.namespace or cli.default_ledger_namespace(load_tool_config())
        with handle_sigterm():
            platform = build_platform(
                args.platform,
                args.context,
                window=args.heartbeat_seconds,
                clock=cli._clock,
                sleep=cli._sleep,
            )
            platform.prepare()
            name = (
                args.name
                or platform.request_name
                or f"{args.experiment[:40].rstrip('-')}-{uuid.uuid4().hex[:10]}"
            )
            outcome, code = _ask(args, platform, namespace, name)
            try:
                return platform.finish(outcome, code)
            except KeyboardInterrupt:  # The run is over; only the telling was cut short.
                return platform.finish(outcome, code)
    except AlreadyAsked as exc:
        say(f"not requested: {exc}")
        return 0
    except (ToolConfigError, EngineError, PlatformError) as exc:
        say(f"not requested: {exc}")
        return EXIT_REFUSED
    except KeyboardInterrupt:
        say("stopped. If a run was asked for already, it notices the silence and does not inject")
        return EXIT_NOT_PASSED


def _ask(
    args: argparse.Namespace, platform: Platform, namespace: str, name: str
) -> tuple[Outcome, int]:
    """Make the request and see it through. Returns how it ended and the exit code for that."""
    try:
        body = run_request_manifest(
            args.experiment,
            name=name,
            namespace=namespace,
            requested_by=args.requested_by or platform.requested_by,
            heartbeat_seconds=args.heartbeat_seconds,
        )
        api = build_api(args.context)
        api.create(namespace, body)
    except Exception as exc:
        say(f"not requested: {api_reason(exc)}")
        return Outcome(f"not requested: {api_reason(exc)}"), EXIT_REFUSED
    say(f"asked for a run of {args.experiment}: {namespace}/{name}")
    step = _Step(api, namespace, name, args.heartbeat_seconds, platform)
    stopped = False
    try:
        try:
            step.follow()
        except (KeyboardInterrupt, _StopAsked) as exc:
            stopped = True
            why = f"{exc}: " if isinstance(exc, _StopAsked) else "stopped: "
            say(f"{why}cancelling the run")
            if not step.cancel():
                message = f"the run is still stopping; its report and {name} will say how it went"
                say(message)
                return Outcome(message, step.status, stopped), EXIT_NOT_PASSED
    except _GaveUp as exc:
        say(str(exc))
        return Outcome(str(exc), step.status, stopped), exc.code
    code = _finish(args, namespace, name, step.status)
    return Outcome(str(step.status.get("message")), step.status, stopped), code


def _finish(args: argparse.Namespace, namespace: str, name: str, status: dict[str, Any]) -> int:
    if args.json:
        print(json.dumps({"request": name, "namespace": namespace, **status}))
    else:
        verdict = status.get("verdict") or str(status.get("phase")).lower()
        run = f" (run {status['runId']})" if status.get("runId") else ""
        print(f"{args.experiment}: {verdict}{run}: {status.get('message')}")
    if status.get("passed") is True:
        return EXIT_PASSED
    return EXIT_REFUSED if status.get("phase") == "Refused" else EXIT_NOT_PASSED


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "request",
        help="ask the in-cluster runner for a run that an on-demand approval allows, and wait "
        "for its verdict",
    )
    p.add_argument("experiment", help="name of the Experiment resource")
    p.add_argument("--context", help="kubeconfig context (default: the pod's own cluster)")
    p.add_argument("--namespace", help="the runner's namespace")
    p.add_argument("--name", help="name of the run request (default: generated)")
    p.add_argument("--requested-by", help="which tool asks, for the report")
    p.add_argument(
        "--heartbeat-seconds",
        type=int,
        default=DEFAULT_HEARTBEAT_SECONDS,
        help="stop the run when this command has been silent for so long (default: %(default)s)",
    )
    p.add_argument(
        "--platform",
        choices=PLATFORMS,
        help="run as a step of this chaos platform, and do what it needs besides an exit code: "
        "stop with a Chaos Mesh Workflow, or write a LitmusChaos ChaosResult",
    )
    p.add_argument("--json", action="store_true", help="print the run request's status as JSON")
    p.set_defaults(func=cmd_request)
