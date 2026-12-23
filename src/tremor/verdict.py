"""The verdict endpoint: what other chaos tools poll to learn how an in-cluster run is going.

Two halves, both off unless the tool config has ``verdictEndpoint``:

- The run Job publishes its verdict as it changes (:class:`VerdictFeed`), so a refutation
  is known at once and not after the restore. It repeats itself every few seconds, so a Job
  that dies stops counting as one that is watching.
- The runner serves ``GET /verdict/<experiment>`` (:func:`serve_verdicts`). Every replica
  can answer, because the answer comes from the Experiment's status and the Job's record.

200 means one of two things: a run is being watched and nothing has refuted it, or the
latest run held, not long ago. Everything else is an error status, whatever the reason, so a
check that looks only at the status code fails safe. A caller can ask a third question with
``require=steady``: whether every probe passes at this moment of a run being watched.

A request needs a bearer token from ``$TREMOR_VERDICT_TOKEN``. The answer names the run and
its verdict and nothing it saw. It is plain HTTP: see docs/verdict-endpoint.md for TLS.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, Literal, Protocol
from urllib.parse import parse_qsl, urlsplit

from tremor.listen import serve_background
from tremor.resources import (
    APPROVAL_PLURAL,
    EXPERIMENT_KIND,
    EXPERIMENT_PLURAL,
    VERSION,
    api_group,
    api_version,
)
from tremor.runner import ProbeResult, Verdict, refuted_so_far, steady_now
from tremor.schema import Experiment, is_external_fault

if TYPE_CHECKING:
    from tremor.engines.base import Injection

log = logging.getLogger("tremor.runner")

TOKEN_ENV = "TREMOR_VERDICT_TOKEN"  # noqa: S105 (a variable name, not a secret)
MIN_TOKEN_LENGTH = 32
PATH = "/verdict/"
READY_PATH = "/readyz"

RUNNING = "running"
#: Not a verdict: what ``require=steady`` asks for.
STEADY = "steady"
STARTING = "starting"
#: How often a Job repeats its verdict, and after how long a silent one is not believed.
BEAT_SECONDS = 5.0
STALE_SECONDS = 30.0
#: How long a finished run's verdict answers for its experiment, unless the caller says.
DEFAULT_MAX_AGE_SECONDS = 3600
#: How long a finished run waits for its last write.
CLOSE_SECONDS = 5.0
#: Health checks often give up after a second or so, so waiting longer helps nobody.
REQUEST_TIMEOUT = 5.0

_FINAL = frozenset(v.value for v in Verdict)
_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")


class VerdictConfigError(Exception):
    """The endpoint cannot be served safely as configured."""


@dataclass(frozen=True)
class LiveVerdict:
    """What a run Job last said about its own run."""

    experiment: str
    job: str
    run_id: str
    verdict: str
    at: datetime
    #: Whether every probe passed its latest check. None once nobody is watching.
    steady: bool | None = None


class VerdictStore(Protocol):
    def get_experiment(self, name: str) -> dict[str, Any] | None: ...

    def get_approval(self, name: str) -> dict[str, Any] | None: ...

    def read_live(self, experiment: str) -> LiveVerdict | None: ...

    def write_live(self, live: LiveVerdict, owner_uid: str) -> None: ...


# --- the run Job ----------------------------------------------------------------------


class VerdictFeed:
    """Publishes one run's verdict while it runs. A run observer that never blocks the run."""

    def __init__(
        self,
        store: VerdictStore,
        experiment: Experiment,
        *,
        job: str,
        owner_uid: str,
        beat_seconds: float = BEAT_SECONDS,
    ) -> None:
        self._store = store
        self._experiment = experiment
        self._job = job
        self._owner_uid = owner_uid
        self._beat = beat_seconds
        self._results: list[ProbeResult] = []
        self._run_id = ""
        #: A watch says so once its first checks have passed: another tool takes "running"
        #: as leave to inject.
        self._verdict = STARTING if is_external_fault(experiment) else RUNNING
        self._steady = False
        self._final = False
        self._problem: str | None = None
        self._lock = threading.Lock()
        self._changed = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="tremor-verdict", daemon=True)

    @property
    def verdict(self) -> str:
        with self._lock:
            return self._verdict

    def _set(self, verdict: str, *, final: bool = False) -> None:
        with self._lock:
            if not final and self._verdict not in {STARTING, RUNNING}:
                return
            self._verdict = verdict
            self._final = final
        self._changed.set()

    def start(self, run_id: str) -> None:
        self._run_id = run_id
        self._changed.set()
        self._thread.start()

    def phase(self, name: str) -> None:
        if name == "halt":
            # Stopped early. If no probe refuted it, it has proved nothing.
            self._set(Verdict.INCONCLUSIVE.value)
        elif name == "hold" and self.verdict == STARTING:
            self._set(RUNNING)

    def injected(self, injection: Injection) -> None:
        """The verdict does not depend on what was injected."""

    def probe(self, result: ProbeResult) -> None:
        self._results.append(result)
        steady = steady_now(self._experiment, self._results)
        with self._lock:
            changed, self._steady = steady != self._steady, steady
        if changed:
            self._changed.set()
        if refuted_so_far(self._experiment, self._results):
            self._set(Verdict.REFUTED.value)

    def finish(self, verdict: str) -> None:
        """The run is over and this is its verdict. Returns at once."""
        self._set(verdict, final=True)

    def close(self, timeout: float | None = None) -> str | None:
        """Give the last write a bounded time. Returns what went wrong, if it did not land."""
        self._thread.join(CLOSE_SECONDS if timeout is None else timeout)
        if not self._thread.is_alive():
            return None
        return self._problem or "the API server did not answer in time"

    def _loop(self) -> None:
        while True:
            # A failed write is tried again soon, as the record goes stale meanwhile.
            self._changed.wait(self._beat if self._problem is None else min(1.0, self._beat))
            self._changed.clear()
            with self._lock:
                verdict, final = self._verdict, self._final
                steady = None if final else self._steady
            live = LiveVerdict(
                experiment=self._experiment.metadata.name,
                job=self._job,
                run_id=self._run_id,
                verdict=verdict,
                at=datetime.now(timezone.utc),
                steady=steady,
            )
            try:
                self._store.write_live(live, self._owner_uid)
            except Exception as exc:
                self._problem = str(exc)
                continue
            self._problem = None
            if final:
                return


def _status(exc: Exception) -> int | None:
    status = getattr(exc, "status", None)
    return status if isinstance(status, int) else None


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        # fromisoformat accepts "Z" only from Python 3.11.
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)


class ConfigMapVerdictStore:
    """Live verdicts in one ConfigMap per Experiment, which is deleted with it."""

    def __init__(self, custom: Any, core_v1: Any, namespace: str) -> None:
        self._custom = custom
        self._core = core_v1
        self._namespace = namespace

    @staticmethod
    def _name(experiment: str) -> str:
        return f"tremor-verdict-{experiment}"

    def _get(self, plural: str, name: str) -> dict[str, Any] | None:
        try:
            obj = self._custom.get_namespaced_custom_object(
                api_group(),
                VERSION,
                self._namespace,
                plural,
                name,
                _request_timeout=REQUEST_TIMEOUT,
            )
        except Exception as exc:
            if _status(exc) == 404:
                return None
            raise
        return dict(obj)

    def get_experiment(self, name: str) -> dict[str, Any] | None:
        return self._get(EXPERIMENT_PLURAL, name)

    def get_approval(self, name: str) -> dict[str, Any] | None:
        return self._get(APPROVAL_PLURAL, name)

    def read_live(self, experiment: str) -> LiveVerdict | None:
        try:
            obj = self._core.read_namespaced_config_map(
                self._name(experiment), self._namespace, _request_timeout=REQUEST_TIMEOUT
            )
        except Exception as exc:
            if _status(exc) == 404:
                return None
            raise
        data = obj.data or {}
        at = _time(data.get("at"))
        if at is None:
            return None
        return LiveVerdict(
            experiment=experiment,
            job=data.get("job", ""),
            run_id=data.get("runId", ""),
            verdict=data.get("verdict", ""),
            at=at,
            steady={"true": True, "false": False}.get(data.get("steady", "")),
        )

    def write_live(self, live: LiveVerdict, owner_uid: str) -> None:
        name = self._name(live.experiment)
        body = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": name,
                "namespace": self._namespace,
                "labels": {"app.kubernetes.io/managed-by": "tremor"},
                "ownerReferences": [
                    {
                        "apiVersion": api_version(),
                        "kind": EXPERIMENT_KIND,
                        "name": live.experiment,
                        "uid": owner_uid,
                        "blockOwnerDeletion": False,
                    }
                ],
            },
            "data": {
                "job": live.job,
                "runId": live.run_id,
                "verdict": live.verdict,
                "at": live.at.isoformat(),
                # Always there, because a patch keeps a key it does not name.
                "steady": "" if live.steady is None else str(live.steady).lower(),
            },
        }
        try:
            self._core.patch_namespaced_config_map(
                name, self._namespace, body, _request_timeout=REQUEST_TIMEOUT
            )
        except Exception as exc:
            if _status(exc) != 404:
                raise
            self._core.create_namespaced_config_map(
                self._namespace, body, _request_timeout=REQUEST_TIMEOUT
            )


def cluster_store(namespace: str) -> ConfigMapVerdictStore:
    """The live cluster, through the pod's service account."""
    from kubernetes import client

    from tremor.kube import IN_CLUSTER, api_client

    api = api_client(IN_CLUSTER)
    return ConfigMapVerdictStore(client.CustomObjectsApi(api), client.CoreV1Api(api), namespace)


# --- the endpoint ---------------------------------------------------------------------


@dataclass(frozen=True)
class Answer:
    code: int
    body: dict[str, Any]


def _not_found(what: str) -> Answer:
    return Answer(404, {"error": f"no such {what}"})


def _in_flight(run: Mapping[str, Any]) -> bool:
    return run.get("phase") in {"Starting", "Running"}


def _latest_run(status: Mapping[str, Any]) -> dict[str, Any] | None:
    """The Experiment's last run, or a refusal to run it if that came after."""
    run: dict[str, Any] | None = status.get("lastRun")
    refusal = status.get("lastRefusal") or {}
    refused_at = _time(refusal.get("at"))
    if refused_at is None or (run is not None and _in_flight(run)):
        return run
    ended = _time((run or {}).get("finishedAt"))
    if ended is not None and ended >= refused_at:
        return run
    return {
        "approval": refusal.get("approval"),
        "phase": "Refused",
        "finishedAt": refusal["at"],
    }


def _run_of(approval: str, status: Mapping[str, Any]) -> dict[str, Any] | None:
    """The run an approval stands for: the latest, if it has a schedule. None before one."""
    runs = status.get("runs") or []
    if runs and not _in_flight(status):
        return {**runs[0], "approval": approval}
    if _in_flight(status) or status.get("finishedAt"):
        return {**status, "approval": approval}
    # Refused before a Job was started, for example an approval nobody signed.
    return {"approval": approval, "phase": "Refused"} if status.get("phase") == "Refused" else None


def _verdict_of(
    store: VerdictStore, experiment: str, run: Mapping[str, Any], now: datetime, max_age: float
) -> str:
    if _in_flight(run):
        live = store.read_live(experiment)
        if live is None or live.job != run.get("job"):
            return STARTING
        if live.verdict == STARTING:
            return STARTING
        if live.verdict == RUNNING:
            fresh = now - live.at <= timedelta(seconds=STALE_SECONDS)
            return RUNNING if fresh else "unknown"
        if now - live.at > timedelta(seconds=max_age):
            return "none"
        return live.verdict if live.verdict in _FINAL else "unknown"
    ended = _time(run.get("finishedAt"))
    if ended is not None and now - ended > timedelta(seconds=max_age):
        return "none"
    phase = run.get("phase")
    if phase == "Completed":
        verdict = run.get("verdict")
        # A verdict of unknown age must not pass.
        return str(verdict) if verdict in _FINAL and ended is not None else "unknown"
    return {"Failed": "failed", "Refused": "refused", "Missed": "refused"}.get(
        str(phase), "unknown"
    )


def _steady_of(
    store: VerdictStore, experiment: str, run: Mapping[str, Any], now: datetime
) -> bool | None:
    """Whether the app is steady at this moment. None if no Job is watching it."""
    if not _in_flight(run):
        return None
    live = store.read_live(experiment)
    if (
        live is None
        or live.job != run.get("job")
        or live.verdict not in {RUNNING, Verdict.REFUTED.value}
        or now - live.at > timedelta(seconds=STALE_SECONDS)
    ):
        return None
    return live.steady


def judge(
    store: VerdictStore,
    experiment: str,
    *,
    now: datetime,
    approval: str | None = None,
    require: Literal["held", "running", "steady"] | None = None,
    max_age: float = DEFAULT_MAX_AGE_SECONDS,
) -> Answer:
    """The verdict of an experiment's latest run, or of the run ``approval`` stands for.

    Both ``running`` and ``held`` pass, or only the one that ``require`` names. ``steady``
    asks about this moment instead: it passes while a Job is watching and every probe passed
    its latest check, even in a run that an earlier failure has refuted.
    """
    if approval is None:
        exp = store.get_experiment(experiment)
        if exp is None:
            return _not_found("experiment")
        run = _latest_run(exp.get("status") or {})
    else:
        apr = store.get_approval(approval)
        if apr is None or (apr.get("spec") or {}).get("experiment") != experiment:
            return _not_found("approval of this experiment")
        run = _run_of(approval, apr.get("status") or {})
    if run is None:
        return Answer(503, {"verdict": "none", "experiment": experiment})
    verdict = _verdict_of(store, experiment, run, now, max_age)
    passes = verdict in ({RUNNING, Verdict.HELD.value} if require is None else {require})
    body: dict[str, Any] = {"verdict": verdict, "experiment": experiment}
    if require == STEADY:
        steady = _steady_of(store, experiment, run, now)
        passes = steady is True
        if steady is not None:
            body["steady"] = steady
    for key in ("approval", "runId", "startedAt", "finishedAt"):
        if run.get(key):
            body[key] = run[key]
    return Answer(200 if passes else 503, body)


def read_tokens(environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The accepted tokens, separated by white space so that one can be replaced."""
    tokens = tuple((os.environ if environ is None else environ).get(TOKEN_ENV, "").split())
    if not tokens:
        raise VerdictConfigError(
            f"verdictEndpoint needs a bearer token in {TOKEN_ENV}; there is no unauthenticated mode"
        )
    if any(len(t) < MIN_TOKEN_LENGTH or not t.isascii() for t in tokens):
        raise VerdictConfigError(
            f"each token in {TOKEN_ENV} must be at least {MIN_TOKEN_LENGTH} ASCII characters, "
            "for example from `openssl rand -hex 32`"
        )
    return tokens


class _BadQuery(Exception):
    pass


def _options(query: str) -> dict[str, Any]:
    """The query as arguments of :func:`judge`.

    Anything not understood is refused: a check with a mistyped option would otherwise
    pass where it was meant to fail.
    """
    options: dict[str, Any] = {}
    parsed: Any
    for key, value in parse_qsl(query, keep_blank_values=True):
        if key == "approval" and _NAME.fullmatch(value):
            name, parsed = "approval", value
        elif key == "require" and value in {Verdict.HELD.value, RUNNING, STEADY}:
            name, parsed = "require", value
        elif key == "maxAge" and re.fullmatch(r"[1-9][0-9]{0,8}", value):
            name, parsed = "max_age", int(value)
        else:
            raise _BadQuery(
                "options are approval=NAME, require=held, require=running or "
                "require=steady, and maxAge=SECONDS, each at most once"
            )
        if name in options:
            raise _BadQuery(f"{key} is given twice")
        options[name] = parsed
    return options


def serve_verdicts(
    store: VerdictStore,
    port: int,
    tokens: tuple[str, ...],
    *,
    bind: str = "",
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> ThreadingHTTPServer:
    """Serve ``GET /verdict/<experiment>`` on a background thread."""
    accepted = [f"Bearer {token}".encode() for token in tokens]

    class Handler(BaseHTTPRequestHandler):
        #: Seconds a client may take to send its request.
        timeout = 5
        server_version = "tremor"
        sys_version = ""

        def _authorized(self) -> bool:
            sent = self.headers.get("Authorization", "").encode("utf-8", "surrogateescape")
            # Every token is compared, so the time taken does not say which came close.
            return any([hmac.compare_digest(sent, token) for token in accepted])

        def do_GET(self) -> None:
            if self.path == READY_PATH:
                self._send(Answer(200, {"ready": True}))
            elif not self._authorized():
                self._send(Answer(401, {"error": "unauthorized"}))
            else:
                self._send(self._answer())

        def _answer(self) -> Answer:
            try:
                url = urlsplit(self.path)
                options = _options(url.query)
            except (_BadQuery, ValueError) as exc:
                return Answer(400, {"error": str(exc)})
            experiment = url.path.removeprefix(PATH)
            if not url.path.startswith(PATH) or not _NAME.fullmatch(experiment):
                return Answer(404, {"error": f"use {PATH}<experiment>"})
            try:
                return judge(store, experiment, now=clock(), **options)
            except Exception as exc:
                log.warning("cannot tell the verdict of %s: %s", experiment, exc)
                return Answer(503, {"verdict": "unknown", "experiment": experiment})

        def _send(self, answer: Answer) -> None:
            data = json.dumps(answer.body).encode("utf-8")
            self.send_response(answer.code)
            if answer.code == 401:
                self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            """A poll every few seconds would drown the runner's own log."""

    return serve_background(Handler, port, name="tremor-verdict", bind=bind)
