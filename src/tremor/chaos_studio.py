"""Azure Chaos Studio: watch an execution, and cancel it when an abort condition trips.

Chaos Studio injects the fault. It documents no step that calls outside code, so it cannot
start a Tremor run. Tremor is started first. It checks steady state, polls until a new
execution runs, and then watches it. It never starts an experiment in Azure.

Two kinds of experiment work the same way here: an experiment (classic), which has
executions, and a scenario in a workspace, which has runs. Microsoft is replacing the first
with the second.

Paths, fields and scenario states follow https://learn.microsoft.com/rest/api/chaosstudio,
api-version 2026-11-01. Microsoft lists no status values for classic executions. Those here
come from its samples and from the portal guide. None of this has run against Azure.
"""

from __future__ import annotations

import contextlib
import http.client
import importlib
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar
from urllib.parse import quote, urlsplit

from tremor.engines.base import EngineError
from tremor.external import ExternalRun

TOOL = "Azure Chaos Studio"
API_VERSION = "2026-11-01"
#: Azure's public cloud. Azure Government and Azure in China have their own.
MANAGEMENT_URL = "https://management.azure.com"

DEFAULT_POLL_SECONDS = 10
#: Azure allows 100 reads of executions in five minutes for a whole subscription.
MIN_POLL_SECONDS = 5
DEFAULT_WAIT_SECONDS = 900

_TIMEOUT_SECONDS = 15
_ATTEMPTS = 4
_RETRY_SECONDS = 2.0
_MAX_RETRY_SECONDS = 30.0
_MAX_PAGES = 50

_RUNNING = "running"
#: The fault is off or going, and the run has not reached its last status.
_ENDING = frozenset({"cleaningup", "canceling", "cancelling"})
_WORKED = frozenset({"success", "succeeded"})
_ENDED = _WORKED | {"partiallysucceeded", "failed", "canceled", "cancelled"}
_WAITING = frozenset(
    {
        "preprocessingqueued",
        "waitingtostart",
        "queued",
        "resolving",
        "generating",
        "validating",
        "validationsucceeded",
        "starting",
        "preparing",
    }
)

#: Method, URL, headers and body in; status, headers (names in lower case) and body out.
Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]


class ChaosStudioError(EngineError):
    """Azure refused, could not be reached, or answered something Tremor cannot use."""

    def __init__(
        self, message: str, *, transient: bool = False, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.transient = transient
        self.retry_after = retry_after


# --- naming the experiment -------------------------------------------------------------

_NAME = r"[^<>%&:?#/\\\s]+"
_GROUP = (
    r"/subscriptions/(?P<subscription>[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})"
    rf"/resourceGroups/(?P<group>{_NAME})/providers/Microsoft\.Chaos"
)
_EXPERIMENT = re.compile(rf"{_GROUP}/experiments/(?P<name>{_NAME})/?", re.IGNORECASE)
_SCENARIO = re.compile(
    rf"{_GROUP}/workspaces/(?P<workspace>{_NAME})/scenarios/(?P<name>{_NAME})/?", re.IGNORECASE
)


@dataclass(frozen=True)
class Resource:
    """A classic experiment or a workspace scenario."""

    path: str
    name: str
    scenario: bool

    @property
    def runs_path(self) -> str:
        return f"{self.path}/{'runs' if self.scenario else 'executions'}"

    def run_path(self, run: str) -> str:
        return f"{self.runs_path}/{quote(run, safe='')}"

    def cancel_path(self, run: str) -> str:
        # The classic call names no execution: it cancels whichever one is running.
        return f"{self.run_path(run) if self.scenario else self.path}/cancel"


def parse_resource_id(text: str) -> Resource:
    for pattern, scenario in ((_EXPERIMENT, False), (_SCENARIO, True)):
        found = pattern.fullmatch(text)
        if found is None or {".", ".."} & set(found.groupdict().values()):
            continue
        path = "/".join(quote(part, safe="") for part in text.rstrip("/").split("/"))
        return Resource(path=path, name=found["name"], scenario=scenario)
    raise ChaosStudioError(
        f"{text!r} is not the resource id of a Chaos Studio experiment or scenario. It looks "
        "like /subscriptions/<id>/resourceGroups/<group>/providers/Microsoft.Chaos/"
        "experiments/<name> or .../workspaces/<workspace>/scenarios/<name>"
    )


# --- talking to Azure ------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect, so the token goes only to the management address."""

    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def send(
    method: str, url: str, headers: dict[str, str], body: bytes | None
) -> tuple[int, dict[str, str], bytes]:
    # ChaosStudioClient only builds https URLs on the management address.
    request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
    try:
        with _OPENER.open(request, timeout=_TIMEOUT_SECONDS) as response:
            found = {k.lower(): v for k, v in response.headers.items()}
            return int(response.status), found, response.read()
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()
    except (OSError, http.client.HTTPException) as exc:
        raise ChaosStudioError(f"could not reach Azure: {exc}", transient=True) from exc


def check_management_url(url: str) -> str:
    """The origin alone, without a trailing slash. The token is sent there."""
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or "@" in parts.netloc
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
    ):
        raise ChaosStudioError(f"the management address must be https://<host>, not {url!r}")
    return f"https://{parts.netloc}"


def azure_token(management_url: str) -> Callable[[], str]:
    """A bearer token for each call, from whatever identity azure-identity finds.

    The library is imported here, so only this path needs it. It caches and renews tokens.
    """
    try:
        identity = importlib.import_module("azure.identity")
    except ImportError as exc:
        raise ChaosStudioError(
            "signing in to Azure needs the azure-identity package, which is not installed"
        ) from exc
    credential = identity.DefaultAzureCredential()
    scope = f"{check_management_url(management_url)}/.default"

    def token() -> str:
        try:
            return str(credential.get_token(scope).token)
        except Exception as exc:  # the library has many, for each way to sign in
            raise ChaosStudioError(f"could not sign in to Azure: {exc}") from exc

    return token


def _json(body: bytes) -> dict[str, Any]:
    try:
        data = json.loads(body)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _refusal(method: str, status: int, headers: dict[str, str], body: bytes) -> ChaosStudioError:
    error = _json(body).get("error")
    said = ""
    if isinstance(error, dict):
        said = ": ".join(str(error[k]) for k in ("code", "message") if error.get(k))
    after = headers.get("retry-after", "")
    return ChaosStudioError(
        f"Azure answered {status} to {method}" + (f": {said[:500]}" if said else ""),
        transient=status in {408, 429} or status >= 500,
        retry_after=float(after) if after.isascii() and after.isdigit() else None,
    )


@dataclass(frozen=True)
class Execution:
    """One execution of an experiment, or one run of a scenario."""

    id: str
    status: str
    started_at: str | None
    stopped_at: str | None

    @property
    def _state(self) -> str:
        return self.status.casefold()

    @property
    def running(self) -> bool:
        return self._state == _RUNNING

    @property
    def ended(self) -> bool:
        if self._state in _ENDED:
            return True
        # A status Tremor does not know. A stop time says the run is over.
        known = self._state in _WAITING | _ENDING or self.running
        return not known and self.stopped_at is not None

    @property
    def over(self) -> bool:
        """Ended, or on its way there: there is nothing left to cancel."""
        return self.ended or self._state in _ENDING

    @property
    def worked(self) -> bool:
        return self._state in _WORKED


def _execution(item: object) -> Execution:
    properties = item.get("properties") if isinstance(item, dict) else None
    if (
        not isinstance(item, dict)
        or not isinstance(properties, dict)
        or not isinstance(item.get("name"), str)
        or not isinstance(properties.get("status"), str)
    ):
        raise ChaosStudioError("Azure returned an execution without a name or a status")

    def when(*names: str) -> str | None:
        found = (properties.get(name) for name in names)
        return next((v for v in found if isinstance(v, str) and v), None)

    return Execution(
        id=item["name"],
        status=properties["status"],
        started_at=when("startedAt", "startTime"),
        stopped_at=when("stoppedAt", "endTime"),
    )


class ChaosStudioClient:
    """Reads and cancels the executions of one experiment or scenario."""

    def __init__(
        self,
        resource: Resource,
        token: Callable[[], str],
        *,
        management_url: str = MANAGEMENT_URL,
        transport: Transport | None = None,
    ) -> None:
        self.resource = resource
        self._origin = check_management_url(management_url)
        self._token = token
        self._send = transport or send

    def _call(self, method: str, url: str, accept: frozenset[int]) -> dict[str, Any]:
        headers = {
            "Authorization": f"Bearer {self._token()}",
            "Accept": "application/json",
            "User-Agent": "tremor",
        }
        body = b"" if method == "POST" else None
        status, answered, payload = self._send(method, url, headers, body)
        if status not in accept:
            raise _refusal(method, status, answered, payload)
        return _json(payload)

    def _url(self, path: str) -> str:
        return f"{self._origin}{path}?api-version={API_VERSION}"

    def list(self) -> list[Execution]:
        found: list[Execution] = []
        url = self._url(self.resource.runs_path)
        for _ in range(_MAX_PAGES):
            page = self._call("GET", url, frozenset({200}))
            items = page.get("value")
            if not isinstance(items, list):
                raise ChaosStudioError("Azure returned no list of executions")
            found += [_execution(item) for item in items]
            link = page.get("nextLink")
            if not link:
                return found
            if not isinstance(link, str) or not link.startswith(f"{self._origin}/"):
                raise ChaosStudioError(
                    "Azure's nextLink leads to another address, so Tremor did not follow it"
                )
            url = link
        raise ChaosStudioError(f"more than {_MAX_PAGES} pages of executions")

    def get(self, run: str) -> Execution:
        # A scenario run that has not ended answers 202.
        path = self.resource.run_path(run)
        return _execution(self._call("GET", self._url(path), frozenset({200, 202})))

    def cancel(self, run: str) -> None:
        path = self.resource.cancel_path(run)
        self._call("POST", self._url(path), frozenset({200, 202, 204}))


# --- watching one execution ------------------------------------------------------------

_T = TypeVar("_T")


def _patiently(call: Callable[[], _T], sleep: Callable[[float], None]) -> _T:
    """Call Azure, and again a few times if the error is one that passes."""
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            return call()
        except ChaosStudioError as exc:
            if not exc.transient or attempt == _ATTEMPTS:
                raise
            pause = exc.retry_after if exc.retry_after is not None else _RETRY_SECONDS * attempt
        sleep(min(pause, _MAX_RETRY_SECONDS))
    raise AssertionError("unreachable")


class ChaosStudioWatch:
    """The execution that starts after Tremor does. See :class:`tremor.external.Watched`."""

    def __init__(
        self,
        client: ChaosStudioClient,
        *,
        cancel_on_abort: bool,
        poll_seconds: float,
        wait_seconds: float,
        settle_seconds: float,
        sleep: Callable[[float], None],
        clock: Callable[[], float],
        on_ready: Callable[[str], None] | None = None,
    ) -> None:
        self._client = client
        self._cancel_on_abort = cancel_on_abort
        self._poll = poll_seconds
        self._wait = wait_seconds
        self._settle = settle_seconds
        self._sleep = sleep
        self._clock = clock
        self._on_ready = on_ready
        #: Executions from before this watch.
        self._earlier: set[str] = set()
        self._mine: Execution | None = None

    @property
    def stops(self) -> bool:
        return self._cancel_on_abort

    @property
    def started_by(self) -> str:
        """For the run record. The subscription and resource group stay out of it."""
        run = f"/{self._mine.id}" if self._mine else ""
        return f"azure-chaos-studio:{self._client.resource.name}{run}"

    def _claim(self, new: list[Execution]) -> None:
        if len(new) > 1:
            raise ChaosStudioError(
                "more than one execution of this experiment is new, so Tremor cannot tell "
                "which to watch"
            )
        if new:
            self._mine = new[0]

    def prepare(self) -> None:
        found = _patiently(self._client.list, self._sleep)
        active = [e for e in found if not e.ended]
        if on := [e for e in active if e.running or e.over]:
            raise ChaosStudioError(
                f"execution {on[0].id} is already {on[0].status}, so steady state cannot be "
                "checked before the fault. Start Tremor first, then the experiment"
            )
        self._claim(active)
        self._earlier = {e.id for e in found}

    def _look(self) -> None:
        if self._mine is not None:
            self._mine = _patiently(lambda: self._client.get(self._id), self._sleep)
            return
        found = _patiently(self._client.list, self._sleep)
        self._claim([e for e in found if e.id not in self._earlier])

    @property
    def _id(self) -> str:
        if self._mine is None:
            raise ChaosStudioError("no execution to watch")
        return self._mine.id

    def await_start(self) -> None:
        if self._on_ready is not None:
            self._on_ready(
                "steady state holds; start the Chaos Studio experiment now"
                if self._mine is None
                else f"steady state holds; waiting for execution {self._mine.id} to run"
            )
        deadline = self._clock() + self._wait
        while True:
            self._look()
            if self._mine is not None and self._mine.running:
                return
            if self._mine is not None and self._mine.over:
                raise ChaosStudioError(
                    f"execution {self._mine.id} was {self._mine.status} before Tremor saw it "
                    "running, so there was no fault to watch"
                )
            left = deadline - self._clock()
            if left <= 0:
                seen = f"it is {self._mine.status}" if self._mine else "there is no new one"
                raise ChaosStudioError(f"no execution ran within {self._wait:g}s: {seen}")
            self._sleep(min(self._poll, left))

    def _until(self, done: Callable[[Execution], bool], *, wait: bool) -> None:
        """Poll until ``done``, for a while. What it last saw is in ``_mine``."""
        deadline = self._clock() + (self._settle if wait else 0)
        while True:
            self._look()
            if self._mine is None or done(self._mine):
                return
            left = deadline - self._clock()
            if left <= 0:
                return
            self._sleep(min(self._poll, left))

    def halt(self, *, wait: bool) -> str | None:
        if self._mine is None:
            return None
        run = self._mine.id
        with contextlib.suppress(ChaosStudioError):  # if this fails, cancel anyway
            self._look()
        if self._mine.ended:
            return f"nothing to cancel, execution {run} was already {self._mine.status}"
        if not self._mine.over:
            try:
                _patiently(lambda: self._client.cancel(run), self._sleep)
            except ChaosStudioError as exc:
                raise ChaosStudioError(
                    f"{exc}. The fault may still be on: cancel execution {run} in Azure"
                ) from exc
        asked = f"asked Azure to cancel execution {run}"
        if not wait:
            return f"{asked}, and did not wait for it"
        try:
            self._until(lambda e: e.ended, wait=True)
        except ChaosStudioError as exc:
            return f"{asked}, but could not read its status since ({exc}): check it in Azure"
        if self._mine.ended:
            return f"{asked}, and it is now {self._mine.status}"
        return (
            f"{asked}, but after {self._settle:g}s it is still {self._mine.status}: "
            "check it in Azure"
        )

    def settle(self, *, wait: bool) -> tuple[ExternalRun | None, str | None]:
        if self._mine is None:
            return None, None
        problem: str | None = None
        try:
            self._until(lambda e: e.ended or not e.over, wait=wait)
        except ChaosStudioError as exc:
            problem = f"Tremor could not read how execution {self._mine.id} went: {exc}"
        mine = self._mine
        if problem is None and not (mine.running or mine.worked):
            problem = (
                f"execution {mine.id} was {mine.status}, so the fault may not have happened "
                "as planned"
            )
        return (
            ExternalRun(
                tool=TOOL,
                name=self._client.resource.name,
                run=mine.id,
                status=mine.status,
                started_at=mine.started_at,
                stopped_at=mine.stopped_at,
            ),
            problem,
        )
