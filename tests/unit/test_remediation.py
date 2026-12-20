from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tremor.findings import Finding, FindingKind
from tremor.patches import apply_patch, make_patch
from tremor.remediation import (
    CommandPatchAuthor,
    FixDraft,
    Proposal,
    ProposalStatus,
    RemediationError,
    approve,
    create_proposal,
    default_template_for,
    edit_patch,
    list_proposals,
    load_proposal,
    propose_from_agent,
    propose_from_template,
    reject,
    require_approved,
    save_proposal,
)

DEPLOYMENT = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  name: checkout
  namespace: shop
spec:
  replicas: 1
  selector:
    matchLabels:
      app: checkout
  template:
    metadata:
      labels:
        app: checkout
    spec:
      containers:
        - name: web
          image: example/checkout:1.0
"""


def _finding(kind: FindingKind = FindingKind.SINGLE_REPLICA) -> Finding:
    return Finding(
        id="f-0123456789ab",
        kind=kind,
        experiment="checkout-survives-pod-loss",
        context="kind-tremor",
        occurrences=3,
        first_seen="2026-12-19T09:00:00Z",
        last_seen="2026-12-19T12:00:00Z",
        latest_report="tremor-reports/checkout-survives-pod-loss/20261219T120000.000000Z",
    )


def _proposal(by: str = "dana") -> Proposal:
    after = DEPLOYMENT.replace("replicas: 1", "replicas: 2")
    return create_proposal(
        _finding(),
        repo="acme/checkout",
        base_branch="main",
        source="template:replicas",
        proposed_by=by,
        title="Run two checkout replicas",
        problem="One pod served checkout.",
        base_files={"deploy/checkout.yaml": DEPLOYMENT},
        patch=make_patch({"deploy/checkout.yaml": (DEPLOYMENT, after)}),
    )


# Proposal records and the two gates


def test_new_proposal_is_proposed_and_unapproved() -> None:
    p = _proposal()

    assert p.status is ProposalStatus.PROPOSED
    assert p.approval is None
    assert p.id.startswith("p-")
    assert p.content_hash().startswith("sha256:")
    assert [f.path for f in p.files] == ["deploy/checkout.yaml"]
    with pytest.raises(RemediationError, match="not approved"):
        require_approved(p)


def test_proposal_refuses_patch_that_does_not_apply_to_base() -> None:
    patch = make_patch({"deploy/checkout.yaml": ("other\n", "changed\n")})

    with pytest.raises(RemediationError, match="does not apply"):
        create_proposal(
            _finding(),
            repo="acme/checkout",
            base_branch="main",
            source="agent",
            proposed_by="dana",
            title="t",
            problem="p",
            base_files={"deploy/checkout.yaml": DEPLOYMENT},
            patch=patch,
        )


def test_proposal_refuses_bad_repo_name() -> None:
    with pytest.raises(RemediationError, match="owner/name"):
        create_proposal(
            _finding(),
            repo="not-a-repo",
            base_branch="main",
            source="agent",
            proposed_by="dana",
            title="t",
            problem="p",
            base_files={},
            patch=make_patch({"a.yaml": (None, "x: 1\n")}),
        )


def test_named_approver_who_differs_from_proposer_can_approve() -> None:
    p = approve(_proposal(by="dana"), by="sam", note="looks right")

    assert p.status is ProposalStatus.APPROVED
    assert p.approval is not None
    assert p.approval.by == "sam"
    assert p.approval.content_hash == p.content_hash()
    assert require_approved(p).by == "sam"


@pytest.mark.parametrize("approver", ["dana", " Dana ", "DANA"])
def test_proposer_cannot_approve_own_proposal(approver: str) -> None:
    with pytest.raises(RemediationError, match="differs from"):
        approve(_proposal(by="dana"), by=approver)


def test_approver_name_is_required() -> None:
    with pytest.raises(RemediationError, match="name"):
        approve(_proposal(), by="  ")


def test_editing_the_diff_clears_the_approval() -> None:
    approved = approve(_proposal(by="dana"), by="sam")
    after = DEPLOYMENT.replace("replicas: 1", "replicas: 3")
    new_patch = make_patch({"deploy/checkout.yaml": (DEPLOYMENT, after)})

    edited = edit_patch(
        approved, new_patch, by="lee", base_files={"deploy/checkout.yaml": DEPLOYMENT}
    )

    assert edited.approval is None
    assert edited.status is ProposalStatus.PROPOSED
    assert edited.id == approved.id
    assert edited.content_hash() != approved.content_hash()
    assert edited.authors == ["dana", "lee"]
    with pytest.raises(RemediationError):
        require_approved(edited)


def test_editor_cannot_approve_their_own_edit() -> None:
    after = DEPLOYMENT.replace("replicas: 1", "replicas: 3")
    edited = edit_patch(
        _proposal(by="dana"),
        make_patch({"deploy/checkout.yaml": (DEPLOYMENT, after)}),
        by="lee",
        base_files={"deploy/checkout.yaml": DEPLOYMENT},
    )

    with pytest.raises(RemediationError, match="differs from"):
        approve(edited, by="lee")
    assert approve(edited, by="sam").status is ProposalStatus.APPROVED


def test_hand_edited_record_no_longer_counts_as_approved(tmp_path: Path) -> None:
    approved = approve(_proposal(), by="sam")
    path = save_proposal(approved, tmp_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["patch"] = data["patch"].replace("+  replicas: 2", "+  replicas: 9")
    path.write_text(json.dumps(data), encoding="utf-8")

    loaded = load_proposal(tmp_path, approved.id)

    assert loaded.status is ProposalStatus.PROPOSED
    with pytest.raises(RemediationError, match="changed since"):
        require_approved(loaded)


def test_rejected_proposal_cannot_be_approved_or_edited() -> None:
    rejected = reject(_proposal(), by="sam", reason="wrong service")

    assert rejected.status is ProposalStatus.REJECTED
    assert rejected.rejection is not None
    assert rejected.rejection.reason == "wrong service"
    with pytest.raises(RemediationError, match="rejected"):
        approve(rejected, by="sam")
    with pytest.raises(RemediationError, match="rejected"):
        edit_patch(rejected, rejected.patch, by="lee", base_files={})
    with pytest.raises(RemediationError, match="rejected"):
        require_approved(rejected)


def test_reject_needs_a_reason() -> None:
    with pytest.raises(RemediationError, match="reason"):
        reject(_proposal(), by="sam", reason=" ")


def test_save_load_and_list(tmp_path: Path) -> None:
    p = approve(_proposal(), by="sam")
    save_proposal(p, tmp_path)

    loaded = load_proposal(tmp_path, p.id)

    assert loaded == p
    assert [x.id for x in list_proposals(tmp_path)] == [p.id]


@pytest.mark.parametrize("bad", ["../x", "p-zz", "p-0123456789ab/../../x", ""])
def test_load_refuses_odd_ids(tmp_path: Path, bad: str) -> None:
    with pytest.raises(RemediationError, match="proposal id"):
        load_proposal(tmp_path, bad)


# Template patches


def test_default_template_only_for_single_replica() -> None:
    assert default_template_for(FindingKind.SINGLE_REPLICA) == "replicas"
    assert default_template_for(FindingKind.REFUTED) is None


def test_replicas_template_changes_exactly_one_line() -> None:
    p = propose_from_template(
        "replicas",
        _finding(),
        repo="acme/checkout",
        base_branch="main",
        proposed_by="dana",
        base_files={"deploy/checkout.yaml": DEPLOYMENT},
    )

    result = apply_patch(p.patch, {"deploy/checkout.yaml": DEPLOYMENT})
    changed = [
        (a, b)
        for a, b in zip(
            DEPLOYMENT.splitlines(), result["deploy/checkout.yaml"].splitlines(), strict=True
        )
        if a != b
    ]
    assert changed == [("  replicas: 1", "  replicas: 2")]
    assert p.source == "template:replicas"
    assert "checkout" in p.title


def test_replicas_template_honours_count() -> None:
    p = propose_from_template(
        "replicas",
        _finding(),
        repo="acme/checkout",
        base_branch="main",
        proposed_by="dana",
        base_files={"deploy/checkout.yaml": DEPLOYMENT},
        replicas=3,
    )

    assert "+  replicas: 3" in p.patch


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (DEPLOYMENT.replace("replicas: 1", "replicas: 2"), "replicas: 1"),
        (DEPLOYMENT.replace("kind: Deployment", "kind: ConfigMap"), "Deployment"),
        (DEPLOYMENT + "---\n" + DEPLOYMENT, "exactly one"),
    ],
    ids=["already-more", "no-deployment", "two-workloads"],
)
def test_replicas_template_refuses_when_it_cannot_be_sure(text: str, message: str) -> None:
    with pytest.raises(RemediationError, match=message):
        propose_from_template(
            "replicas",
            _finding(),
            repo="acme/checkout",
            base_branch="main",
            proposed_by="dana",
            base_files={"deploy/checkout.yaml": text},
        )


def test_replicas_template_refuses_out_of_range_count() -> None:
    with pytest.raises(RemediationError, match="between"):
        propose_from_template(
            "replicas",
            _finding(),
            repo="acme/checkout",
            base_branch="main",
            proposed_by="dana",
            base_files={"deploy/checkout.yaml": DEPLOYMENT},
            replicas=1,
        )


def test_pdb_template_adds_a_new_file_beside_the_workload() -> None:
    p = propose_from_template(
        "pdb",
        _finding(FindingKind.RESTORE_SLOW),
        repo="acme/checkout",
        base_branch="main",
        proposed_by="dana",
        base_files={"deploy/checkout.yaml": DEPLOYMENT},
    )

    result = apply_patch(p.patch, {"deploy/checkout.yaml": DEPLOYMENT})
    assert set(result) == {"deploy/checkout-pdb.yaml"}
    pdb = result["deploy/checkout-pdb.yaml"]
    assert "kind: PodDisruptionBudget" in pdb
    assert "namespace: shop" in pdb
    assert "app: checkout" in pdb
    assert "minAvailable: 1" in pdb
    assert "evict" in p.problem.lower()


def test_unknown_template_is_refused() -> None:
    with pytest.raises(RemediationError, match="unknown template"):
        propose_from_template(
            "make-it-fast",
            _finding(),
            repo="acme/checkout",
            base_branch="main",
            proposed_by="dana",
            base_files={"deploy/checkout.yaml": DEPLOYMENT},
        )


def test_template_needs_exactly_one_file() -> None:
    with pytest.raises(RemediationError, match="one file"):
        propose_from_template(
            "replicas",
            _finding(),
            repo="acme/checkout",
            base_branch="main",
            proposed_by="dana",
            base_files={"a.yaml": DEPLOYMENT, "b.yaml": DEPLOYMENT},
        )


# Agent-written fixes


class _Recorder:
    def __init__(self, code: int, out: dict[str, Any] | str) -> None:
        self.code = code
        self.out = out if isinstance(out, str) else json.dumps(out)
        self.calls: list[tuple[list[str], dict[str, Any]]] = []

    def __call__(self, argv: list[str], stdin: bytes, timeout: float) -> tuple[int, bytes]:
        self.calls.append((argv, json.loads(stdin)))
        return self.code, self.out.encode()


def _agent_fix(count: int = 2) -> dict[str, Any]:
    after = DEPLOYMENT.replace("replicas: 1", f"replicas: {count}")
    return {
        "title": "Scale checkout to two replicas",
        "problem": "Checkout ran as a single pod.",
        "patch": make_patch({"deploy/checkout.yaml": (DEPLOYMENT, after)}),
    }


def test_agent_fix_becomes_a_proposal_marked_as_agent() -> None:
    run = _Recorder(0, _agent_fix())
    author = CommandPatchAuthor("my-agent --fix", run=run)

    p = propose_from_agent(
        author,
        _finding(),
        repo="acme/checkout",
        base_branch="main",
        proposed_by="dana",
        base_files={"deploy/checkout.yaml": DEPLOYMENT},
    )

    assert p.source == "agent"
    assert p.status is ProposalStatus.PROPOSED
    argv, payload = run.calls[0]
    assert argv == ["my-agent", "--fix"]
    assert payload["finding"]["kind"] == "single_replica"
    assert payload["repo"] == "acme/checkout"
    assert payload["files"] == [{"path": "deploy/checkout.yaml", "content": DEPLOYMENT}]
    assert "latestReport" not in payload["finding"]


@pytest.mark.parametrize(
    ("code", "out", "message"),
    [
        (1, _agent_fix(), "exited with 1"),
        (0, "not json", "not valid JSON"),
        (0, {**_agent_fix(), "extra": 1}, "validation"),
        (0, {**_agent_fix(), "patch": "nonsense"}, "patch"),
    ],
    ids=["exit", "not-json", "extra-field", "bad-patch"],
)
def test_agent_failures_are_reported_not_hidden(
    code: int, out: dict[str, Any] | str, message: str
) -> None:
    author = CommandPatchAuthor("my-agent", run=_Recorder(code, out))

    with pytest.raises(RemediationError, match=message):
        propose_from_agent(
            author,
            _finding(),
            repo="acme/checkout",
            base_branch="main",
            proposed_by="dana",
            base_files={"deploy/checkout.yaml": DEPLOYMENT},
        )


def test_agent_may_not_touch_files_it_was_not_given() -> None:
    fix = {
        "title": "t",
        "problem": "p",
        "patch": make_patch({"other/secret.yaml": ("a: 1\n", "a: 2\n")}),
    }
    author = CommandPatchAuthor("my-agent", run=_Recorder(0, fix))

    with pytest.raises(RemediationError, match="not given"):
        propose_from_agent(
            author,
            _finding(),
            repo="acme/checkout",
            base_branch="main",
            proposed_by="dana",
            base_files={"deploy/checkout.yaml": DEPLOYMENT},
        )


def test_agent_may_add_a_file_only_beside_the_files_it_was_given() -> None:
    inside = {"title": "t", "problem": "p", "patch": make_patch({"deploy/pdb.yaml": (None, "x\n")})}
    outside = {"title": "t", "problem": "p", "patch": make_patch({"Makefile": (None, "x\n")})}
    files = {"deploy/checkout.yaml": DEPLOYMENT}

    ok = propose_from_agent(
        CommandPatchAuthor("a", run=_Recorder(0, inside)),
        _finding(),
        repo="acme/checkout",
        base_branch="main",
        proposed_by="dana",
        base_files=files,
    )
    assert [f.path for f in ok.files] == ["deploy/pdb.yaml"]
    with pytest.raises(RemediationError, match="not given"):
        propose_from_agent(
            CommandPatchAuthor("a", run=_Recorder(0, outside)),
            _finding(),
            repo="acme/checkout",
            base_branch="main",
            proposed_by="dana",
            base_files=files,
        )


def test_secrets_are_never_sent_to_the_agent() -> None:
    manifest = "apiVersion: v1\nkind: Secret\nmetadata:\n  name: db\ndata:\n  pw: aGk=\n"
    run = _Recorder(0, _agent_fix())

    with pytest.raises(RemediationError, match="Secret"):
        propose_from_agent(
            CommandPatchAuthor("a", run=run),
            _finding(),
            repo="acme/checkout",
            base_branch="main",
            proposed_by="dana",
            base_files={"deploy/checkout.yaml": DEPLOYMENT, "deploy/db.yaml": manifest},
        )
    assert run.calls == []


def test_fix_draft_limits() -> None:
    with pytest.raises(ValueError, match="at most"):
        FixDraft.model_validate({"title": "t", "problem": "p", "patch": "x" * 70_000})


def test_hand_edited_authors_clear_the_approval() -> None:
    approved = approve(_proposal(by="dana"), by="sam")

    changed = approved.model_copy(update={"authors": ["someone-else"]})

    assert changed.status is ProposalStatus.PROPOSED


def test_approval_by_an_author_never_counts_even_if_written_by_hand() -> None:
    p = _proposal(by="dana")
    forged = p.model_copy(
        update={
            "approval": approve(_proposal(by="dana"), by="sam").approval.model_copy(  # type: ignore[union-attr]
                update={"by": "Dana"}
            )
        }
    )

    with pytest.raises(RemediationError, match="author"):
        require_approved(forged)
    assert forged.status is ProposalStatus.PROPOSED
