"""Run requests in the chart: who may ask, and that asking is all they may do."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tremor.resources import api_group

from .helm_chart import JOB, NAMESPACE, RUNNER, Rbac, Subject, named, of_kind, render, render_raw

REQUESTS = "experimentrunrequests"
STEP = Subject("chaos-mesh", "tremor-step")
ASKS = {
    "runRequests": {
        "requesters": [
            {"kind": "ServiceAccount", "name": STEP.name, "namespace": STEP.namespace},
            {"kind": "Group", "name": "chaos-platform"},
        ]
    }
}


def _can(docs: list[dict[str, Any]], who: Subject, verb: str, resource: str) -> bool:
    return Rbac(docs).can(who, verb, resource, group=api_group(), namespace=NAMESPACE)


def test_nobody_may_ask_by_default(tmp_path: Path) -> None:
    docs = render(tmp_path)
    assert named(docs, "Role", "tremor-requester")["metadata"]["namespace"] == NAMESPACE
    bound = [b["roleRef"]["name"] for b in of_kind(docs, "RoleBinding")]
    assert "tremor-requester" not in bound


def test_a_requester_may_ask_and_nothing_else(tmp_path: Path) -> None:
    docs = render(tmp_path, ASKS)
    for verb in ("create", "get", "list", "watch", "patch"):
        assert _can(docs, STEP, verb, REQUESTS)
    for verb, resource in (
        ("patch", f"{REQUESTS}/status"),
        ("create", "experimentapprovals"),
        ("patch", "experimentapprovals"),
        ("create", "experiments"),
        ("patch", "experiments"),
        ("patch", "experimentapprovals/status"),
    ):
        assert not _can(docs, STEP, verb, resource)
    (rule,) = named(docs, "Role", "tremor-requester")["rules"]
    assert rule["resources"] == [REQUESTS]


def test_people_and_groups_can_be_named_too(tmp_path: Path) -> None:
    subjects = named(render(tmp_path, ASKS), "RoleBinding", "tremor-requester")["subjects"]
    assert subjects[1] == {
        "kind": "Group",
        "name": "chaos-platform",
        "apiGroup": "rbac.authorization.k8s.io",
    }


@pytest.mark.parametrize(
    "who",
    [
        {"kind": "ServiceAccount", "name": "x"},
        {"kind": "Robot", "name": "x"},
        {"name": "x"},
    ],
)
def test_a_requester_that_names_nobody_is_refused(tmp_path: Path, who: dict[str, str]) -> None:
    result = render_raw({"runRequests": {"requesters": [who]}}, tmp_path)
    assert result.returncode != 0
    assert "requesters" in result.stderr


def test_the_runner_answers_and_the_job_reads(tmp_path: Path) -> None:
    docs = render(tmp_path)
    for verb in ("get", "list", "delete"):
        assert _can(docs, RUNNER, verb, REQUESTS)
    assert _can(docs, RUNNER, "patch", f"{REQUESTS}/status")
    assert _can(docs, JOB, "get", REQUESTS)
    for account in (RUNNER, JOB):
        assert not _can(docs, account, "create", REQUESTS)
        assert not _can(docs, account, "patch", REQUESTS)
    assert not _can(docs, JOB, "patch", f"{REQUESTS}/status")
