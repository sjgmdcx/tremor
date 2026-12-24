"""Runs these unit tests against the Go runner as well as the Python one.

With ``TREMOR_GO_PARITY`` naming the parity binary (``make go-parity`` builds it), the
functions both runners have are replaced here by ones that do the work twice:

- ``reconcile_once`` runs the Python pass on a copy of the fake cluster and the Go pass on
  the cluster itself, and fails if the two leave anything different behind.
- The pure functions (spec hash, validation, schedules, change windows, signatures, the tool
  config, verdicts) are called in both and must agree.
- ``RunnerMetrics`` is the Go one.

So every test of the runner's behaviour is a test of both. The Go code under test is the
code the image ships: the parity binary only lets it be called over stdin and stdout, one
JSON message a line, and asks back for anything it would ask the API server.
"""

from __future__ import annotations

import atexit
import base64
import copy
import json
import os
import subprocess
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from tremor import (
    changewindow,
    controller,
    metrics,
    resources,
    runner_loop,
    schedule,
    schema,
    signed_approval,
    sshsig,
    toolconfig,
    verdict,
)
from tremor.apigroup import api_group
from tremor.killswitch import HaltFlag
from tremor.lease import LeaseConflictError

BINARY_ENV = "TREMOR_GO_PARITY"

Handlers = Mapping[str, Callable[..., Any]]


class GoError(RuntimeError):
    """The Go side failed the call."""


def _plain(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(value, bytes):
        return value.decode("utf-8", "surrogateescape")
    raise TypeError(f"{type(value).__name__} cannot be sent to the Go runner")


class GoRunner:
    def __init__(self, binary: str) -> None:
        self._process = subprocess.Popen(  # noqa: S603
            [binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8"
        )
        atexit.register(self.close)

    def close(self) -> None:
        self._process.kill()
        self._process.wait()

    def _send(self, message: dict[str, Any]) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write(json.dumps(message, default=_plain) + "\n")
        self._process.stdin.flush()

    def _receive(self) -> dict[str, Any]:
        assert self._process.stdout is not None
        line = self._process.stdout.readline()
        if not line:
            raise GoError(f"the parity binary exited with {self._process.wait()}")
        message: dict[str, Any] = json.loads(line)
        return message

    def call(self, method: str, args: dict[str, Any], handlers: Handlers | None = None) -> Any:
        self._send({"call": method, "args": args})
        while True:
            message = self._receive()
            if "failed" in message:
                raise GoError(message["failed"])
            if "ask" not in message:
                return message.get("done")
            try:
                reply = {"ok": (handlers or {})[message["ask"]](*message["args"])}
            except Exception as exc:
                reply = {
                    "error": str(exc),
                    "status": getattr(exc, "status", 0),
                    "conflict": isinstance(exc, LeaseConflictError),
                }
            self._send(reply)


_go: GoRunner | None = None


def go() -> GoRunner:
    assert _go is not None
    return _go


# --- the reconcile pass -----------------------------------------------------------------

_reconcile_in_python = controller.reconcile_once
#: These say what a validator wrote, and the two have different validators.
_OWN_WORDS = ("invalid ExperimentApproval", "invalid ExperimentRunRequest")


def _halt(flag: HaltFlag | None) -> dict[str, Any] | None:
    if flag is None:
        return None
    at = flag.at.isoformat() if flag.at else None
    return {"reason": flag.reason, "by": flag.by, "at": at}


def _cluster_handlers(api: Any, leases: Any) -> dict[str, Callable[..., Any]]:
    names = [
        "list_experiments",
        "list_approvals",
        "list_run_requests",
        "list_jobs",
        "create_job",
        "job_message",
        "patch_experiment_status",
        "patch_approval_status",
        "patch_run_request_status",
        "delete_run_request",
    ]
    handlers: dict[str, Callable[..., Any]] = {n: getattr(api, n) for n in names}
    handlers["read_halt"] = lambda ns: _halt(api.read_halt(ns))
    handlers["read_lease"] = leases.read
    return handlers


def _in_own_words(obj: dict[str, Any]) -> bool:
    status = obj.get("status") or {}
    return status.get("phase") == "Invalid" or str(status.get("message")).startswith(_OWN_WORDS)


def _state(cluster: Any, result: controller.ReconcileResult) -> dict[str, Any]:
    kinds = {
        "experiment": cluster.experiments,
        "approval": cluster.approvals,
        "request": cluster.run_requests,
    }

    def comparable(objects: dict[str, Any]) -> dict[str, Any]:
        found = copy.deepcopy(objects)
        for obj in filter(_in_own_words, found.values()):
            assert obj["status"]["message"]
            obj["status"]["message"] = "(the validator's own words)"
        return found

    # Each rewrites what the other said in its own words, so those writes do not count.
    writes = [
        (kind, name)
        for kind, name in cluster.status_writes
        if not _in_own_words(kinds[kind].get(name, {}))
    ]

    return {
        "experiments": comparable(cluster.experiments),
        "approvals": comparable(cluster.approvals),
        "run_requests": comparable(cluster.run_requests),
        "jobs": cluster.jobs,
        "leases": cluster.leases.objects,
        "status_writes": writes,
        "result": result,
    }


def _finished(raw: dict[str, Any]) -> controller.FinishedRun:
    return controller.FinishedRun(**raw)


def reconcile_once(
    api: Any, leases: Any, ctx: controller.RunnerContext, *, now: datetime | None = None
) -> controller.ReconcileResult:
    now = now or datetime.now(timezone.utc)
    twin = copy.deepcopy(api)
    try:
        expected = _reconcile_in_python(twin, twin.leases, ctx, now=now)
    except Exception:
        expected = None
    args = {
        "namespace": ctx.namespace,
        "config": ctx.config,
        "defaultImage": ctx.default_image,
        "apiGroup": api_group(),
        "now": now,
    }
    raw = go().call("reconcile", args, _cluster_handlers(api, leases))
    assert expected is not None, "the Python pass failed and the Go pass did not"
    result = controller.ReconcileResult(
        jobs_created=raw["jobs_created"],
        needs_recover=raw["needs_recover"],
        finished=[_finished(f) for f in raw["finished"]],
        experiments=raw["experiments"],
        running=raw["running"],
    )
    ours, theirs = _state(api, result), _state(twin, expected)
    for part, value in theirs.items():
        assert ours[part] == value, (
            f"the runners differ in {part}:\nGo {ours[part]}\nPython {value}"
        )
    return result


# --- pure functions -----------------------------------------------------------------------


def _agree(python: Any, golang: Any, what: str) -> None:
    assert golang == python, f"{what}: Python says {python!r} and Go says {golang!r}"


def _spec_hash(original: Callable[..., str]) -> Callable[..., str]:
    def spec_hash(name: str, spec: dict[str, Any]) -> str:
        digest = original(name, spec)
        _agree(digest, go().call("spec_hash", {"name": name, "spec": spec}), "spec hash")
        return digest

    return spec_hash


def go_refusal(doc: dict[str, Any]) -> str | None:
    """Why the Go runner refuses an experiment in either format, or None if it does not."""
    answer: str | None = go().call("validate", {"doc": doc, "apiGroup": api_group()})
    return answer


def _json_only(value: Any) -> bool:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return True


def _experiment(original: Callable[..., Any]) -> Callable[..., Any]:
    def experiment_from_document(data: dict[str, Any]) -> Any:
        # A cluster holds JSON only. A date or a NaN in a local file never gets that far.
        comparable = _json_only(data)
        try:
            found = original(data)
        except Exception as exc:
            if comparable and go_refusal(data) is None:
                pytest.fail(f"only Python refuses this: {exc}")
            raise
        if comparable:
            refusal = go_refusal(data)
            assert refusal is None, f"only Go refuses this: {refusal}"
        return found

    return experiment_from_document


def _optional_time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _next_after(original: Any) -> Any:
    def next_after(self: Any, after: datetime, seed: str | None = None) -> datetime | None:
        found: datetime | None = original(self, after, seed)
        raw = go().call("next_after", {"schedule": self, "after": after, "seed": seed})
        _agree(found, _optional_time(raw), f"next time of {self.describe()} after {after}")
        return found

    return next_after


def _latest_due(original: Any) -> Any:
    def latest_due(
        self: Any, after: datetime, now: datetime, seed: str | None = None
    ) -> datetime | None:
        found: datetime | None = original(self, after, now, seed)
        args = {"schedule": self, "after": after, "now": now, "seed": seed}
        raw = go().call("latest_due", args)
        _agree(found, _optional_time(raw), f"latest time of {self.describe()} by {now}")
        return found

    return latest_due


def _refusal(original: Any) -> Any:
    def refusal(self: Any, start: datetime, seconds: int) -> changewindow.Refusal | None:
        found: changewindow.Refusal | None = original(self, start, seconds)
        raw = go().call("refusal", {"windows": self, "start": start, "seconds": seconds})
        ours = None if found is None else {"message": found.message, "status": found.to_status()}
        _agree(ours, raw, "change windows")
        return found

    return refusal


def _verify(original: Callable[..., None]) -> Callable[..., None]:
    def verify(key: Any, signature: str, message: bytes, namespace: str) -> None:
        line = f"{key.key_type} {base64.b64encode(key.blob).decode()}"
        args = {"key": line, "signature": signature, "message": message, "namespace": namespace}
        problem = go().call("verify", args)
        try:
            original(key, signature, message, namespace)
        except sshsig.SignatureError as exc:
            if problem is None:
                pytest.fail(f"only Python refuses this signature: {exc}")
            raise
        assert problem is None, f"only Go refuses this signature: {problem}"

    return verify


def _authenticate(original: Callable[..., Any]) -> Callable[..., Any]:
    def authenticate(approval: Any, settings: Any, *, now: datetime, standing: bool) -> Any:
        args = {"approval": approval, "settings": settings, "now": now, "standing": standing}
        answer = go().call("authenticate", args)
        try:
            proofs = original(approval, settings, now=now, standing=standing)
        except signed_approval.ApprovalRefusedError as exc:
            incomplete = isinstance(exc, signed_approval.ApprovalIncompleteError)
            _agree(incomplete, answer["incomplete"], "four eyes")
            _agree(str(exc), answer["refused"], "why the approval is refused")
            raise
        assert answer["refused"] is None, f"only Go refuses this approval: {answer['refused']}"
        return proofs

    return authenticate


def _load_config(original: Callable[..., Any]) -> Callable[..., Any]:
    def load_tool_config(path: Path | str | None = None) -> Any:
        file = Path(path) if path is not None else toolconfig.default_config_path()
        problem = go().call("load_config", {"path": str(file)})
        config = original(path)
        if toolconfig._on_read_only_mount(file):
            return config  # a pretence of the test's, which Go cannot see
        assert problem is None, f"only Go refuses this tool config: {problem}"
        return config

    return load_tool_config


# --- metrics and verdicts -------------------------------------------------------------------


class GoMetrics:
    """The Go runner's metrics, behind the interface of :class:`tremor.metrics.RunnerMetrics`."""

    def __init__(self) -> None:
        self._id = go().call("metrics_new", {})

    def _call(self, method: str, handlers: Handlers | None = None, **args: Any) -> Any:
        return go().call(f"metrics_{method}", {"id": self._id, **args}, handlers)

    def observe(self, result: Any) -> None:
        self._call(
            "observe",
            finished=[vars(f) for f in result.finished],
            experiments=result.experiments,
            running=result.running,
        )

    def read_ledger(self, store: Any, now: datetime) -> None:
        def entries() -> list[dict[str, Any]]:
            return [
                {"entry": s.entry.model_dump_json(by_alias=True), "heartbeat": s.heartbeat_at}
                for s in store.list()
            ]

        self._call("read_ledger", {"list_ledger": entries}, now=now)

    def set_leading(self, leading: bool) -> None:
        self._call("set_leading", leading=leading)

    def render(self) -> str:
        return str(self._call("render"))


def _store_handlers(store: Any) -> dict[str, Callable[..., Any]]:
    def live(name: str) -> dict[str, Any] | None:
        found = store.read_live(name)
        return None if found is None else dict(vars(found))

    return {
        "get_experiment": store.get_experiment,
        "get_approval": store.get_approval,
        "read_live": live,
    }


def _judge(original: Callable[..., verdict.Answer]) -> Callable[..., verdict.Answer]:
    def judge(store: Any, experiment: str, *, now: datetime, **options: Any) -> verdict.Answer:
        found = original(store, experiment, now=now, **options)
        args = {"experiment": experiment, "now": now, **options}
        raw = go().call("judge", args, _store_handlers(store))
        _agree({"code": found.code, "body": found.body}, raw, "verdict")
        return found

    return judge


def install(binary: str) -> None:
    """Swap the functions. Runs before any test module imports them."""
    global _go
    _go = GoRunner(binary)
    controller.reconcile_once = reconcile_once
    metrics.RunnerMetrics = GoMetrics  # type: ignore[assignment,misc]
    runner_loop.RunnerMetrics = GoMetrics  # type: ignore[assignment,attr-defined,misc]
    resources.spec_hash = _spec_hash(resources.spec_hash)
    controller.spec_hash = resources.spec_hash  # type: ignore[attr-defined]
    schema.experiment_from_document = _experiment(schema.experiment_from_document)
    controller.experiment_from_document = (  # type: ignore[attr-defined]
        schema.experiment_from_document
    )
    schedule.Schedule.next_after = _next_after(schedule.Schedule.next_after)  # type: ignore[method-assign]
    schedule.Schedule.latest_due = _latest_due(schedule.Schedule.latest_due)  # type: ignore[method-assign]
    windows = changewindow.ChangeWindowSettings
    windows.refusal = _refusal(windows.refusal)  # type: ignore[method-assign]
    sshsig.verify = _verify(sshsig.verify)
    signed_approval.authenticate = _authenticate(signed_approval.authenticate)
    controller.authenticate = signed_approval.authenticate  # type: ignore[attr-defined]
    toolconfig.load_tool_config = _load_config(toolconfig.load_tool_config)
    verdict.judge = _judge(verdict.judge)


if os.environ.get(BINARY_ENV):
    install(os.environ[BINARY_ENV])
