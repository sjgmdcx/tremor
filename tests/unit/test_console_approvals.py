"""Approving in the console: what it offers, what it writes, and that a run Job accepts it."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives import serialization

from tremor.console.approvals import Approvals, ConflictError, load_signing_key
from tremor.console.index import RunIndex
from tremor.console.server import make_server
from tremor.console.signin import SignIn
from tremor.console.sources import DirectorySource, SourceError
from tremor.resources import ExperimentApproval, spec_hash, to_manifest
from tremor.signed_approval import authenticate
from tremor.toolconfig import ToolConfig

from .fake_idp import CLIENT_ID, CLIENT_SECRET, FakeIdp
from .runner_fakes import FakeCluster
from .signers import ALICE, CONSOLE, key_line, sign, signed_approval
from .test_console_signin import URL, Browser

NS = "tremor-system"
NAME = "demo-survives-pod-loss"


class Cluster(FakeCluster):
    """What the console may do in the cluster: read, create approvals and sign them."""

    def create_approval(self, namespace: str, body: dict[str, Any]) -> None:
        if body["metadata"]["name"] in self.approvals:
            raise ConflictError("exists")
        self.add_approval(body)

    def sign_approval(self, namespace: str, body: dict[str, Any]) -> None:
        self.approvals[body["metadata"]["name"]] = body


def _config(idp: FakeIdp, **approvals: Any) -> ToolConfig:
    people = [
        {"name": "alice", "signIn": "alice@example.com"},
        {"name": "bob", "signIn": "bob@example.com"},
        {"name": "carol", "sshKeys": [key_line(ALICE)]},
    ]
    return ToolConfig.model_validate(
        {
            "approvals": {"approvers": people, "consoleKey": key_line(CONSOLE), **approvals},
            "console": {
                "signIn": {
                    "issuer": idp.issuer,
                    "clientId": CLIENT_ID,
                    "url": URL,
                    "viewers": ["vera@example.com"],
                }
            },
        }
    )


@pytest.fixture
def idp() -> Iterator[FakeIdp]:
    provider = FakeIdp()
    yield provider
    provider.close()


@pytest.fixture
def manifest(valid_yaml: str) -> dict[str, Any]:
    return to_manifest(yaml.safe_load(valid_yaml), namespace=NS)


@pytest.fixture
def cluster(manifest: dict[str, Any]) -> Cluster:
    c = Cluster()
    c.add_experiment(manifest)
    return c


class Console:
    def __init__(self, config: ToolConfig, idp: FakeIdp, cluster: Cluster, reports: Path) -> None:
        self.idp = idp
        self.config = config
        self.server = make_server(
            RunIndex(DirectorySource(reports)),
            0,
            sign_in=SignIn(config, CLIENT_SECRET),
            approvals=Approvals(cluster, NS, config.approvals, CONSOLE),
        )
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def as_user(self, name: str) -> Browser:
        self.idp.claims["email"] = f"{name}@example.com"
        browser = Browser(self.server.server_address[1], self.idp)
        assert browser.sign_in()[0] == 302
        return browser

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def consoles(idp: FakeIdp, cluster: Cluster, tmp_path: Path) -> Iterator[Any]:
    made: list[Console] = []

    def make(**approvals: Any) -> Console:
        made.append(Console(_config(idp, **approvals), idp, cluster, tmp_path))
        return made[-1]

    yield make
    for console in made:
        console.close()


def _listed(browser: Browser) -> dict[str, Any]:
    status, _, body = browser("/api/v1/approvals")
    assert status == 200, body
    (item,) = json.loads(body)["experiments"]
    assert isinstance(item, dict)
    return item


def _approve(browser: Browser, item: dict[str, Any], **extra: Any) -> tuple[int, dict[str, Any]]:
    body = {"experiment": item["name"], "specHash": item["specHash"], **extra}
    status, _, answer = browser("/api/v1/approvals", method="POST", body=body)
    return status, json.loads(answer)


def _proofs(console: Console, cluster: Cluster) -> list[tuple[str, str]]:
    """What a run Job makes of the one approval in the cluster."""
    (doc,) = cluster.approvals.values()
    approval = ExperimentApproval.from_resource(doc)
    now = datetime.now(timezone.utc)
    proofs = authenticate(approval, console.config.approvals, now=now, standing=False)
    return [(p.approver, p.method) for p in proofs]


def test_an_approver_sees_the_whole_experiment_and_approves_it(
    consoles: Any, cluster: Cluster, manifest: dict[str, Any]
) -> None:
    console = consoles()
    browser = console.as_user("alice")
    item = _listed(browser)
    assert item["name"] == NAME
    assert item["state"] == "unapproved"
    assert item["specHash"] == spec_hash(NAME, manifest["spec"])
    assert yaml.safe_load(item["yaml"]) == manifest["spec"]
    assert item["canApprove"] is True
    status, answer = _approve(browser, item, note="Game day")
    assert status == 201
    assert _proofs(console, cluster) == [("alice", "console")]
    (doc,) = cluster.approvals.values()
    assert doc["metadata"]["name"] == answer["approval"]
    assert doc["spec"]["note"] == "Game day"
    after = _listed(browser)
    assert (after["state"], after["canApprove"]) == ("approved", False)


def test_the_console_approves_only_the_version_on_the_page(consoles: Any, cluster: Cluster) -> None:
    browser = consoles().as_user("alice")
    item = _listed(browser)
    cluster.experiments[NAME]["spec"]["duration"] = "45s"
    status, answer = _approve(browser, item)
    assert status == 409
    assert "changed" in answer["error"]
    assert cluster.approvals == {}


def test_a_viewer_cannot_approve(consoles: Any, cluster: Cluster) -> None:
    browser = consoles().as_user("vera")
    item = _listed(browser)
    assert item["canApprove"] is False
    assert _approve(browser, item)[0] == 403
    assert cluster.approvals == {}


def test_nobody_approves_without_signing_in(consoles: Any, cluster: Cluster, idp: FakeIdp) -> None:
    console = consoles()
    stranger = Browser(console.server.server_address[1], idp)
    assert stranger("/api/v1/approvals")[0] == 401
    item = {"name": NAME, "specHash": "sha256:" + "0" * 64}
    assert _approve(stranger, item)[0] == 401


def test_the_approver_is_whoever_signed_in_not_whoever_the_page_says(
    consoles: Any, cluster: Cluster
) -> None:
    browser = consoles().as_user("alice")
    item = _listed(browser)
    assert _approve(browser, item, approver="bob")[0] == 400
    assert cluster.approvals == {}


def test_four_eyes_takes_two_people(consoles: Any, cluster: Cluster) -> None:
    console = consoles(fourEyes=True)
    alice, bob = console.as_user("alice"), console.as_user("bob")
    assert _approve(alice, _listed(alice))[0] == 201
    waiting = _listed(alice)
    assert waiting["state"] == "needs-second"
    assert waiting["signedBy"] == ["alice"]
    assert waiting["canApprove"] is False
    assert _approve(alice, waiting)[0] == 409
    assert _listed(bob)["canApprove"] is True
    assert _approve(bob, _listed(bob))[0] == 200
    assert _proofs(console, cluster) == [("alice", "console"), ("bob", "console")]
    assert _listed(bob)["state"] == "approved"


def test_the_console_completes_an_approval_signed_on_the_command_line(
    consoles: Any, cluster: Cluster, manifest: dict[str, Any]
) -> None:
    console = consoles(fourEyes=True)
    doc = signed_approval_by_carol(manifest)
    cluster.add_approval(doc)
    bob = console.as_user("bob")
    item = _listed(bob)
    assert item["signedBy"] == ["carol"]
    assert _approve(bob, item)[0] == 200
    assert _proofs(console, cluster) == [("carol", "ssh"), ("bob", "console")]


def signed_approval_by_carol(manifest: dict[str, Any], **extra: Any) -> dict[str, Any]:
    from tremor.resources import approval_manifest

    now = datetime.now(timezone.utc)
    doc = approval_manifest(
        manifest,
        approval_name="by-hand",
        approved_by="carol",
        namespace=NS,
        approved_at=now,
        **extra,
    )
    return sign(doc, "carol", key=ALICE, at=now)


def test_a_forged_or_spent_approval_does_not_count(
    consoles: Any, cluster: Cluster, manifest: dict[str, Any]
) -> None:
    browser = consoles().as_user("alice")
    cluster.add_approval(signed_approval(manifest, "forged", "mallory", namespace=NS))
    assert _listed(browser)["state"] == "unapproved"
    assert _approve(browser, _listed(browser))[0] == 201
    (name,) = [n for n in cluster.approvals if n != "forged"]
    cluster.approvals[name]["status"] = {"phase": "Completed"}
    assert _listed(browser)["state"] == "unapproved"


def test_an_invalid_experiment_cannot_be_approved(consoles: Any, cluster: Cluster) -> None:
    browser = consoles().as_user("alice")
    cluster.experiments[NAME]["spec"]["blastRadius"]["maxPods"] = 99
    item = _listed(browser)
    assert (item["state"], item["canApprove"]) == ("invalid", False)
    assert "maxPods" in item["problem"]
    status, _ = _approve(browser, {**item, "specHash": "sha256:" + "0" * 64})
    assert status == 409


def test_an_on_demand_approval_does_not_stand_in_for_one_that_runs_now(
    consoles: Any, cluster: Cluster, manifest: dict[str, Any]
) -> None:
    """It waits for other tools to ask, so somebody can still approve a run of their own."""
    limits = {"maxRuns": 5, "until": "2999-01-01T00:00:00Z"}
    cluster.add_approval(signed_approval_by_carol(manifest, on_demand=limits))
    alice = consoles().as_user("alice")
    item = _listed(alice)
    assert item["state"] == "unapproved"
    assert _approve(alice, item)[0] == 201
    assert len(cluster.approvals) == 2


def test_a_standing_approval_says_what_it_commits_to(consoles: Any, cluster: Cluster) -> None:
    cluster.experiments[NAME]["spec"]["schedule"] = {"cron": "0 10 * * tue"}
    item = _listed(consoles().as_user("alice"))
    assert "0 10 * * tue" in item["schedule"]


@pytest.mark.parametrize(
    "send",
    [
        {"headers": {"Origin": "https://evil.example"}},
        {"headers": {"Content-Type": "text/plain"}},
        {"body": ["not", "an", "object"]},
        {"body": {"experiment": NAME}},
    ],
    ids=["origin", "content-type", "shape", "missing"],
)
def test_malformed_and_foreign_requests_are_refused(
    consoles: Any, cluster: Cluster, send: dict[str, Any]
) -> None:
    browser = consoles().as_user("alice")
    body = {"experiment": NAME, "specHash": _listed(browser)["specHash"]}
    status, _, _ = browser("/api/v1/approvals", method="POST", **{"body": body, **send})
    assert 400 <= status < 500
    assert cluster.approvals == {}


def test_a_huge_body_is_refused_unread(consoles: Any, cluster: Cluster) -> None:
    browser = consoles().as_user("alice")
    status, _, _ = browser("/api/v1/approvals", method="POST", body={"note": "x" * 70_000})
    assert status == 413


# --- the signing key ---------------------------------------------------------------------


def _private(key: Any) -> str:
    return str(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption(),
        ).decode()
    )


def test_the_signing_key_must_be_the_one_in_the_config(idp: FakeIdp) -> None:
    settings = _config(idp).approvals
    assert load_signing_key(_private(CONSOLE), settings)
    with pytest.raises(SourceError, match="consoleKey"):
        load_signing_key(_private(ALICE), settings)
    with pytest.raises(SourceError, match="Ed25519"):
        load_signing_key("nonsense", settings)
