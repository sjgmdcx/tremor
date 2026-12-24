"""Random cases for the two runners, on top of every hand-written test of the Python one.

They run only when the Go runner's parity binary is there (see go_runner.py). The seeds are
fixed, so a failure repeats.
"""

from __future__ import annotations

import copy
import json
import os
import random
import re
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor import controller
from tremor.killswitch import HaltFlag
from tremor.resources import run_request_manifest, to_manifest
from tremor.schema import ExperimentLoadError, experiment_from_document
from tremor.toolconfig import ToolConfig

from .go_runner import BINARY_ENV
from .runner_fakes import FakeCluster
from .signers import APPROVALS, signed_approval

pytestmark = pytest.mark.skipif(
    not os.environ.get(BINARY_ENV), reason=f"needs the Go runner's parity binary in {BINARY_ENV}"
)

NS = "tremor-system"
START = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
EXAMPLES = sorted((Path(__file__).parents[2] / "examples").rglob("*.tremor.yaml"))

# --- validation -----------------------------------------------------------------------------

#: Python alone takes "5" or true for a number. The CRD has the types too, so the API server
#: refuses such a value before either runner sees it.
WRONG_TYPE = re.compile(r"only Go refuses this: .*got \w+, want \w+")

#: What a field may be changed to.
VALUES: tuple[Any, ...] = (
    *(None, True, False, 0, 1, -1, 3, 99, 0.5, 100, 101, 10**12),
    *("", " ", "x", "UPPER", "a" * 300, "demo", "kube-system", "30s", "10m", "2h", "0s", "1.5s"),
    *("app=demo", "app in (a, b)", "not a selector!", "http://demo.demo.svc/healthz"),
    *("ftp://demo", "10.0.0.0/8", "nonsense/99", "held", "Deployment", "é", "\n"),
    *([], {}, [""], ["demo"], [1], {"kind": "Deployment", "name": "demo"}),
)


def _places(node: Any) -> Iterator[tuple[Any, Any]]:
    """Every (container, key or index) in a document."""
    keys = list(node) if isinstance(node, dict) else range(len(node))
    for key in keys:
        yield node, key
        if isinstance(node[key], (dict, list)):
            yield from _places(node[key])


def _mutate(doc: dict[str, Any], donors: list[dict[str, Any]], rng: random.Random) -> None:
    container, key = rng.choice(list(_places(doc)))
    what = rng.randrange(5)
    if what == 0:
        del container[key]
    elif what == 1:
        container[key] = copy.deepcopy(rng.choice(VALUES))
    elif what == 2 and isinstance(container, dict):
        container[rng.choice(["surprise", "name", "type", "namespace", "percent"])] = "demo"
    else:
        # The same field as another example has it.
        name = key if isinstance(key, str) else None
        found = [c[k] for d in donors for c, k in _places(d) if k == name]
        if found:
            container[key] = copy.deepcopy(rng.choice(found))


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name.split(".")[0])
def test_both_refuse_the_same_broken_experiments(path: Path) -> None:
    donors = [yaml.safe_load(p.read_text("utf-8")) for p in EXAMPLES]
    base = yaml.safe_load(path.read_text("utf-8"))
    rng = random.Random(path.name)
    accepted = refused = 0
    for number in range(150):
        doc = copy.deepcopy(base)
        for _ in range(rng.choice([1, 1, 2, 3])):
            if doc:
                _mutate(doc, donors, rng)
        try:
            # Compares the two and fails on a difference (go_runner.py).
            experiment_from_document(doc)
            accepted += 1
        except (ValidationError, ValueError, ExperimentLoadError):
            refused += 1
        except AssertionError as exc:
            if WRONG_TYPE.search(str(exc)):
                refused += 1
                continue
            raise AssertionError(f"case {number}: {exc}\n{yaml.safe_dump(doc)}") from exc
    assert accepted, "every change was refused, so nothing was learnt"
    assert refused


# --- the reconcile pass ----------------------------------------------------------------------


def _manifest(name: str, rng: random.Random) -> dict[str, Any]:
    doc: dict[str, Any] = yaml.safe_load(rng.choice(EXAMPLES).read_text("utf-8"))
    if "spec" not in doc:
        doc = to_manifest(doc, namespace=NS)
    doc["metadata"]["name"] = name
    spec = doc["spec"]
    spec.pop("schedule", None)
    kind = rng.randrange(4)
    if kind == 0:
        spec["schedule"] = {
            "cron": rng.choice(["*/30 * * * *", "0 10 * * *", "15 */2 * * mon-wed"])
        }
        if rng.random() < 0.3:
            spec["schedule"]["until"] = "2026-12-22"
    elif kind == 1:
        spec["schedule"] = {
            "random": {"days": ["mon", "tue", "wed"], "start": "09:00", "end": "17:00"}
        }
        spec["schedule"]["random"]["runsPerDay"] = rng.choice([1, 2])
    elif rng.random() < 0.1:
        spec["fault"]["type"] = "no-such-fault"
    return doc


def _config(rng: random.Random) -> ToolConfig:
    config: dict[str, Any] = {
        "approvals": {**APPROVALS, "fourEyes": rng.random() < 0.3, "validHours": 24},
        "runner": {"jobTtlSeconds": 3600},
        "changeWindows": {},
    }
    if rng.random() < 0.95:
        config["runner"]["jobImage"] = "registry.example/tremor@sha256:" + "a" * 64
    if rng.random() < 0.5:
        config["changeWindows"] = {
            "timeZone": rng.choice(["UTC", "Europe/Dublin", "America/New_York"]),
            "allowed": [
                {"name": "hours", "days": ["mon", "tue"], "start": "09:00", "end": "16:00"}
            ],
            "freezes": [{"name": "party", "from": "2026-12-22", "to": "2026-12-22"}],
        }
    return ToolConfig.model_validate(config)


def _stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _disturb(cluster: FakeCluster, now: datetime, step: int, rng: random.Random) -> None:
    """One thing people, Jobs or the cluster may do between two passes."""
    open_jobs = [n for n, j in cluster.jobs.items() if not (j["status"].keys() - {"active"})]
    what = rng.randrange(14)
    if what <= 3 and cluster.experiments:
        exp = rng.choice(list(cluster.experiments.values()))
        plain = {k: exp[k] for k in ("apiVersion", "kind", "spec")}
        plain["metadata"] = {"name": exp["metadata"]["name"], "namespace": NS}
        limits = None
        if "schedule" not in exp["spec"] and rng.random() < 0.6:
            until = _stamp(now + timedelta(hours=rng.choice([1, 30])))
            limits = {"maxRuns": rng.choice([1, 3]), "until": until}
        by = rng.choice([("alice",), ("alice", "bob"), ("mallory",)])
        try:
            approval = signed_approval(
                plain, f"approval-{step}", *by, namespace=NS, at=now, on_demand=limits
            )
        except (ValidationError, ValueError):
            return  # an invalid Experiment cannot be approved
        cluster.add_approval(approval, created=_stamp(now))
    elif what <= 6 and cluster.experiments:
        name = rng.choice([*cluster.experiments, "nobody"])
        request = run_request_manifest(name, name=f"ask-{step}", namespace=NS, requested_by="tool")
        cluster.add_run_request(
            request, created=_stamp(now - timedelta(seconds=rng.choice([0, 300])))
        )
    elif what <= 9 and open_jobs:
        job = rng.choice(open_jobs)
        body = {
            "status": rng.choice(["completed", "aborted"]),
            "verdict": rng.choice(["held", "refuted", "inconclusive"]),
            "runId": f"run{step}",
            "restoreOk": rng.random() < 0.8,
            "restoreSeconds": rng.choice([0, 3.25, 700]),
            "abortCause": rng.choice([None, "probe", "cancelled"]),
            "reports": [{"store": "volume", "delivered": rng.random() < 0.5, "error": "full"}],
        }
        if rng.random() < 0.15:
            body = {"refused": "not this time", "refusal": {"rule": "x"}}
        message = rng.choice([json.dumps(body)] * 6 + ["", "not json", "[]"])
        cluster.finish_job(job, succeeded=rng.random() < 0.7, message=message)
    elif what == 10 and open_jobs:
        cluster.start_job(rng.choice(open_jobs))
    elif what == 11 and open_jobs:
        del cluster.jobs[rng.choice(open_jobs)]
    elif what == 12:
        cluster.halt = None if cluster.halt else HaltFlag(reason="party", by="bob", at=now)
        cluster.fail_read_halt = rng.random() < 0.2
        cluster.fail_create_job = rng.random() < 0.3
    elif what == 13 and rng.random() < 0.3:
        objects: Any = rng.choice([cluster.approvals, cluster.run_requests, cluster.experiments])
        if objects:
            del objects[rng.choice(list(objects))]


@pytest.mark.parametrize("seed", range(15))
def test_both_do_the_same_with_a_busy_cluster(seed: int) -> None:
    """Two days of people, tools and Jobs doing things in no order. Each pass is compared."""
    rng = random.Random(seed)
    cluster, now = FakeCluster(), START
    for name in ("one", "two", "three"):
        cluster.add_experiment(_manifest(name, rng), created=_stamp(START))
    ctx = controller.RunnerContext(namespace=NS, config=_config(rng), holder="runner-0")
    for step in range(60):
        for _ in range(rng.randrange(3)):
            _disturb(cluster, now, step, rng)
        controller.reconcile_once(cluster, cluster.leases, ctx, now=now)
        now += timedelta(seconds=rng.choice([10, 10, 60, 600, 1800, 7200]))
