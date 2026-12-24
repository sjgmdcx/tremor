"""Approving experiments in the console.

The console holds an SSH key and signs for a person who has signed in. That signature goes
on an ``ExperimentApproval``, which is all the console can write. It starts nothing: the
runner picks the approval up, and the run Job checks the signature against
``approvals.consoleKey`` and the person against ``approvals.approvers`` before it injects.

An approver approves the version on their screen. If the Experiment has changed by the time
they press the button, nothing is approved.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol

import yaml
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from tremor import sshsig
from tremor.console.signin import User
from tremor.console.sources import SourceError
from tremor.controller import TERMINAL_PHASES
from tremor.resources import (
    ExperimentApproval,
    ResourceError,
    approval_manifest,
    default_approval_name,
    spec_hash,
)
from tremor.schema import ExperimentLoadError, experiment_from_document
from tremor.signed_approval import (
    NAMESPACE,
    ApprovalIncompleteError,
    ApprovalRefusedError,
    add_signature,
    authenticate,
)
from tremor.toolconfig import ApprovalSettings

SIGNING_KEY_ENV = "TREMOR_CONSOLE_SIGNING_KEY"
log = logging.getLogger("tremor.console")


class ConflictError(Exception):
    """What the person approved is no longer what is there."""


class NotAnApproverError(Exception):
    """The person signed in may read, and not approve."""


class ApprovalsApi(Protocol):
    def list_experiments(self, namespace: str) -> list[dict[str, Any]]: ...

    def get_experiment(self, namespace: str, name: str) -> dict[str, Any] | None: ...

    def list_approvals(self, namespace: str) -> list[dict[str, Any]]: ...

    def create_approval(self, namespace: str, body: dict[str, Any]) -> None:
        """Raises :class:`ConflictError` if one of that name exists."""
        ...

    def sign_approval(self, namespace: str, body: dict[str, Any]) -> None:
        """Store the signatures in ``body``. Raises :class:`ConflictError` if it changed."""
        ...


class ApprovalRequest(BaseModel):
    """What the page sends. Who approves is never in it: that is whoever signed in."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", frozen=True
    )

    experiment: str = Field(max_length=253)
    spec_hash: str = Field(max_length=100)
    note: str | None = Field(default=None, max_length=2000)


@dataclass(frozen=True)
class _Open:
    """An approval of the current spec that has not run yet and whose signatures are good."""

    doc: dict[str, Any]
    signed_by: list[str]
    complete: bool


def load_signing_key(text: str | None, settings: ApprovalSettings) -> Ed25519PrivateKey:
    if settings.console_key is None:
        raise SourceError("approving in the console needs approvals.consoleKey in the tool config")
    try:
        key = serialization.load_ssh_private_key((text or "").encode(), password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise SourceError(
            f"${SIGNING_KEY_ENV} must hold an Ed25519 SSH private key without a passphrase"
        ) from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise SourceError(f"${SIGNING_KEY_ENV} must be an Ed25519 key (ssh-keygen -t ed25519)")
    if sshsig.public_key_of(key).blob != sshsig.parse_public_key(settings.console_key).blob:
        raise SourceError(
            f"${SIGNING_KEY_ENV} is not the private half of approvals.consoleKey in the tool config"
        )
    return key


class Approvals:
    def __init__(
        self,
        api: ApprovalsApi,
        namespace: str,
        settings: ApprovalSettings,
        key: Ed25519PrivateKey,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._api = api
        self.namespace = namespace
        self._settings = settings
        self._key = key
        self._now = now
        #: One approval at a time, so a double click cannot make two.
        self._lock = threading.Lock()

    def overview(self, user: User) -> dict[str, Any]:
        try:
            experiments = self._api.list_experiments(self.namespace)
            approvals = self._api.list_approvals(self.namespace)
        except Exception as exc:
            raise SourceError(f"cannot read Experiments from the cluster: {exc}") from exc
        items = [self._describe(e, approvals, user) for e in experiments]
        return {
            "namespace": self.namespace,
            "fourEyes": self._settings.four_eyes,
            "experiments": sorted(items, key=lambda i: str(i["name"])),
        }

    def approve(self, user: User, request: ApprovalRequest) -> tuple[str, bool]:
        """Sign for ``user``. Returns the approval's name, and whether it is a new one."""
        if user.approver is None:
            raise NotAnApproverError(f"{user.identity} is not in approvals.approvers")
        with self._lock:
            doc, created = self._sign(user.approver, request)
        name = str(doc["metadata"]["name"])
        log.info("%s signed approval %s of %s", user.identity, name, request.experiment)
        return name, created

    def _sign(self, approver: str, request: ApprovalRequest) -> tuple[dict[str, Any], bool]:
        try:
            experiment = self._api.get_experiment(self.namespace, request.experiment)
            approvals = self._api.list_approvals(self.namespace)
        except Exception as exc:
            raise SourceError(f"cannot read from the cluster: {exc}") from exc
        if experiment is None:
            raise ConflictError(f"there is no Experiment {request.experiment!r} any more")
        try:
            standing = experiment_from_document(experiment).schedule is not None
            digest = spec_hash(request.experiment, experiment["spec"])
        except (ExperimentLoadError, ResourceError, ValueError) as exc:
            raise ConflictError(f"{request.experiment} is not a valid experiment") from exc
        if digest != request.spec_hash:
            raise ConflictError(
                f"{request.experiment} has changed since you opened it; read it again"
            )
        now = self._now().replace(microsecond=0)
        current = self._open(request.experiment, digest, approvals, standing)
        if current is not None and (current.complete or approver in current.signed_by):
            raise ConflictError(
                f"{request.experiment} is already approved"
                if current.complete
                else f"you have signed already; {request.experiment} needs someone else too"
            )
        if current is not None:
            doc = current.doc
        else:
            doc = approval_manifest(
                experiment,
                approval_name=default_approval_name(request.experiment, digest, now),
                approved_by=approver,
                note=(request.note or "").strip() or None,
                namespace=self.namespace,
                approved_at=now,
            )
        signed = add_signature(
            doc,
            approver=approver,
            method="console",
            signed_at=now,
            signer=lambda text: sshsig.sign(self._key, text, NAMESPACE),
        )
        try:
            if current is None:
                self._api.create_approval(self.namespace, signed)
            else:
                self._api.sign_approval(self.namespace, signed)
        except ConflictError:
            raise
        except Exception as exc:
            raise SourceError(f"the cluster did not accept the approval: {exc}") from exc
        return signed, current is None

    def _open(
        self, name: str, digest: str, approvals: list[dict[str, Any]], standing: bool
    ) -> _Open | None:
        """The approval this experiment is waiting to run on, a complete one first."""
        found: list[_Open] = []
        for doc in approvals:
            if (doc.get("status") or {}).get("phase") in TERMINAL_PHASES:
                continue
            try:
                approval = ExperimentApproval.from_resource(doc)
            except ResourceError:
                continue
            if approval.spec.experiment != name or approval.spec.spec_hash != digest:
                continue
            if approval.spec.on_demand is not None:
                # It waits for another tool to ask, and starts nothing for whoever is here.
                continue
            complete = True
            try:
                authenticate(approval, self._settings, now=self._now(), standing=standing)
            except ApprovalIncompleteError:
                complete = False
            except ApprovalRefusedError:
                continue
            signers = [self._settings.find(s.approver) for s in approval.spec.signatures]
            found.append(_Open(doc, [s.name for s in signers if s is not None], complete))
        return next((f for f in found if f.complete), found[0] if found else None)

    def _describe(
        self, doc: dict[str, Any], approvals: list[dict[str, Any]], user: User
    ) -> dict[str, Any]:
        name = str(doc["metadata"]["name"])
        spec = doc.get("spec") or {}
        item: dict[str, Any] = {
            "name": name,
            "yaml": yaml.safe_dump(spec, sort_keys=False, allow_unicode=True),
            "specHash": None,
            "state": "invalid",
            "canApprove": False,
            "signedBy": [],
            "phase": None,
            "message": None,
            "schedule": None,
            "problem": None,
            "hypothesis": str(spec.get("hypothesis") or ""),
            "faultType": str((spec.get("fault") or {}).get("type") or ""),
            "target": str((spec.get("blastRadius") or {}).get("namespace") or ""),
        }
        try:
            experiment = experiment_from_document(doc)
            digest = spec_hash(name, spec)
        except (ExperimentLoadError, ResourceError, ValidationError, ValueError) as exc:
            return {**item, "problem": str(exc)[:2000]}
        schedule = experiment.schedule
        current = self._open(name, digest, approvals, schedule is not None)
        state = "unapproved"
        if current is not None:
            state = "approved" if current.complete else "needs-second"
        signed_by = current.signed_by if current is not None else []
        status = (current.doc.get("status") or {}) if current is not None else {}
        return {
            **item,
            "specHash": digest,
            "state": state,
            "signedBy": signed_by,
            "phase": status.get("phase"),
            "message": status.get("message"),
            "schedule": schedule.describe() if schedule is not None else None,
            "canApprove": user.approver is not None
            and state != "approved"
            and user.approver not in signed_by,
        }


def build_api() -> tuple[ApprovalsApi, str]:
    """The cluster this pod runs in, and its namespace."""
    from tremor.engines.base import EngineError
    from tremor.kube import IN_CLUSTER, api_client, pod_namespace
    from tremor.run_resource import KubeClusterApi

    class _Api(KubeClusterApi):
        def create_approval(self, namespace: str, body: dict[str, Any]) -> None:
            self._write(
                self._custom.create_namespaced_custom_object, namespace, "experimentapprovals", body
            )

        def sign_approval(self, namespace: str, body: dict[str, Any]) -> None:
            meta = body["metadata"]
            patch = {
                # Refused if someone else signed in the meantime, so no signature is lost.
                "metadata": {"resourceVersion": meta.get("resourceVersion")},
                "spec": {"signatures": body["spec"]["signatures"]},
            }
            self._write(
                self._custom.patch_namespaced_custom_object,
                namespace,
                "experimentapprovals",
                meta["name"],
                patch,
                _content_type="application/merge-patch+json",
            )

        def _write(
            self, call: Callable[..., Any], namespace: str, plural: str, *rest: Any, **options: Any
        ) -> None:
            try:
                call(self._group, self._version, namespace, plural, *rest, **options)
            except Exception as exc:
                if self._status(exc) == 409:
                    raise ConflictError("somebody else got there first; read it again") from exc
                raise

    namespace = pod_namespace()
    if namespace is None:
        raise SourceError("--approvals works only in a pod, with its service account")
    try:
        return _Api(api_client(IN_CLUSTER)), namespace
    except EngineError as exc:
        raise SourceError(str(exc)) from exc
