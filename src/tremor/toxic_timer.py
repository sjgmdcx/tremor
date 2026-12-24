"""The timer Job that takes a run's toxic away if the run did not.

A toxic has no expiry: Toxiproxy keeps it until somebody deletes it or the process ends.
Tremor deletes its own on an abort and at restore, and ``tremor recover`` does it for a run
that died. This Job covers the case where neither happens. The engine starts it before it adds
the toxic and deletes it once the toxic is gone. If nobody deletes the Job, it waits until
the fault window is over and then deletes the toxic itself.

It calls Toxiproxy's API in each pod directly and has no Kubernetes credentials, so it works
while the Kubernetes API is down. It deletes one toxic by name, and only a name that Tremor
gives. It never calls ``/reset``, which would clear everybody's.
"""

from __future__ import annotations

import argparse
import re
import signal
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

COMMAND = "toxic-timer"
COMPONENT = "toxic-timer"
TOXIC_PREFIX = "tremor-"
_TOXIC_RE = re.compile(r"tremor-[a-z0-9-]+")

#: How long the timer goes on trying to delete a toxic, and how long its check goes on
#: trying to reach the pods. A network policy can take a moment to let a new pod out.
RETRY_SECONDS = 300
CHECK_SECONDS = 20
_POLL_SECONDS = 5.0
#: Longer than the longest wait of a tcp-reset, which Toxiproxy sits out before it answers.
_TIMEOUT_SECONDS = 20.0
#: What the Job may take on top: pulling the image, starting, starting again elsewhere.
_SPARE_SECONDS = 300
_NONROOT_UID = 65532


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


# No proxy from the environment: these are pod addresses.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _call(method: str, url: str) -> int:
    """The status of the answer. Raises OSError if there is none."""
    request = urllib.request.Request(url, method=method, headers={"User-Agent": "tremor"})  # noqa: S310
    try:
        with _opener.open(request, timeout=_TIMEOUT_SECONDS) as answer:
            return int(answer.status)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code


def _until_done(method: str, urls: Sequence[str], done: set[int], seconds: float) -> dict[str, str]:
    """Call every URL until each has given a status in ``done``. Returns the rest, and why."""
    left = dict.fromkeys(urls, "not tried")
    started = _now()
    while True:
        for url in list(left):
            try:
                status = _call(method, url)
            except OSError as exc:
                left[url] = str(exc)
                continue
            if status in done:
                del left[url]
            else:
                left[url] = f"HTTP {status}"
        if not left or (_now() - started).total_seconds() >= seconds:
            return left
        _sleep(_POLL_SECONDS)


def _report(left: dict[str, str]) -> int:
    for url, why in left.items():
        print(f"{url}: {why}", file=sys.stderr)
    return 1 if left else 0


def _stop(*_: Any) -> None:
    # The first process of a container gets no default action for a signal.
    raise SystemExit(0)


def run(args: argparse.Namespace) -> int:
    proxies = [f"{api}/proxies/{args.proxy}" for api in args.api]
    if args.check:
        return _report(_until_done("GET", proxies, {200}, CHECK_SECONDS))
    signal.signal(signal.SIGTERM, _stop)
    print(f"toxic {args.toxic} on proxy {args.proxy} may stay until {args.until.isoformat()}")
    while (left := (args.until - _now()).total_seconds()) > 0:
        _sleep(left)
    toxics = [f"{proxy}/toxics/{args.toxic}" for proxy in proxies]
    failed = _until_done("DELETE", toxics, {204, 404}, RETRY_SECONDS)
    if not failed:
        print(f"toxic {args.toxic} is gone")
        return 0
    print(
        "these could not be cleared; a Toxiproxy that has ended took its toxics with it:",
        file=sys.stderr,
    )
    return _report(failed)


def _toxic(name: str) -> str:
    if _TOXIC_RE.fullmatch(name) is None:
        raise argparse.ArgumentTypeError(f"{name!r} is not a toxic that Tremor made")
    return name


def add_parser(sub: Any) -> None:
    parser = sub.add_parser(
        COMMAND, help="used by the clean-up Job of a TCP fault: remove its toxic at a set time"
    )
    parser.add_argument("--until", required=True, type=datetime.fromisoformat)
    parser.add_argument("--proxy", required=True)
    parser.add_argument("--toxic", required=True, type=_toxic)
    parser.add_argument("--api", required=True, action="append", help="address of a Toxiproxy API")
    parser.add_argument(
        "--check", action="store_true", help="only check that every API can be reached"
    )
    parser.set_defaults(func=run)


def timer_job(
    *,
    name: str,
    namespace: str,
    image: str,
    service_account: str | None,
    labels: dict[str, str],
    seconds: float,
    until: datetime,
    proxy: str,
    toxic: str,
    apis: Sequence[str],
) -> dict[str, Any]:
    """The Job, due at ``until``, ``seconds`` from now. It passes Pod Security "restricted".

    Its init container runs the check, so the Job is ready only once it has reached every
    Toxiproxy. The service account only lends its image pull secrets: no token is mounted.
    """
    args = [COMMAND, "--until", until.isoformat(), "--proxy", proxy, "--toxic", toxic]
    for api in apis:
        args += ["--api", api]
    base: dict[str, Any] = {
        "image": image,
        "resources": {
            "requests": {"cpu": "10m", "memory": "64Mi"},
            "limits": {"memory": "256Mi"},
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "capabilities": {"drop": ["ALL"]},
            "seccompProfile": {"type": "RuntimeDefault"},
        },
    }
    every = {
        **labels,
        "app.kubernetes.io/name": "tremor",
        "app.kubernetes.io/component": COMPONENT,
        "app.kubernetes.io/managed-by": "tremor",
    }
    pod: dict[str, Any] = {
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": 5,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": _NONROOT_UID,
            "runAsGroup": _NONROOT_UID,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "initContainers": [{"name": "check", "args": [*args, "--check"], **base}],
        "containers": [{"name": "timer", "args": args, **base}],
    }
    if service_account is not None:
        pod["serviceAccountName"] = service_account
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": namespace, "labels": every},
        "spec": {
            # A new pod for one lost with its node. The time it is due does not move.
            "backoffLimit": 4,
            "activeDeadlineSeconds": int(seconds) + RETRY_SECONDS + _SPARE_SECONDS,
            "ttlSecondsAfterFinished": 3600,
            "template": {"metadata": {"labels": every}, "spec": pod},
        },
    }
