"""Experiments and approvals as Kubernetes resources.

An experiment manifest has the usual Kubernetes shape, so Flux or Argo CD can
deliver it like any other manifest:

.. code-block:: yaml

    apiVersion: <api group>/v1alpha1
    kind: Experiment
    metadata:
      name: demo-survives-pod-loss
    spec:
      description: One pod of the demo app is deleted.
      hypothesis: ...
      fault: {type: pod-delete}
      blastRadius: {namespace: tremor-demo, labelSelector: app=demo, maxPods: 1}
      duration: 30s

The spec holds what the old flat ``tremor/v1alpha1`` file held at its top level,
with ``metadata.description`` moved to ``spec.description`` because Kubernetes
drops unknown metadata keys. Tremor still reads old files and ``tremor convert``
rewrites them.

An ``ExperimentApproval`` approves one exact spec, by hash, for one run, for every run on
its schedule, or with ``onDemand`` for a limited number of requested ones. Who approved is
proved by its signatures; see :mod:`tremor.signed_approval`. The hash
covers the experiment's name and its spec as JSON with sorted keys, so it is the
same whether it is worked out from a file or from the object the API server
returns.

The API group comes from :mod:`tremor.apigroup`: ``$TREMOR_API_GROUP``, else
``apiGroup`` in the tool config, else the default. Nothing else names it. After
changing it, ``tremor manifests`` regenerates every file that depends on it.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime
from typing import Annotated, Any, Literal

import yaml
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from pydantic.alias_generators import to_camel

from tremor.apigroup import API_GROUP_ENV
from tremor.apigroup import DEFAULT_API_GROUP as DEFAULT_API_GROUP
from tremor.apigroup import api_group as api_group

VERSION = "v1alpha1"
#: The flat file format from before experiments were resources.
LEGACY_API_VERSION = "tremor/v1alpha1"

EXPERIMENT_KIND = "Experiment"
EXPERIMENT_PLURAL = "experiments"
APPROVAL_KIND = "ExperimentApproval"
APPROVAL_PLURAL = "experimentapprovals"
RUN_REQUEST_KIND = "ExperimentRunRequest"
RUN_REQUEST_PLURAL = "experimentrunrequests"


def api_version(group: str | None = None) -> str:
    """``<group>/v1alpha1`` for the configured group, or for ``group`` if given."""
    return f"{group or api_group()}/{VERSION}"


def label_prefix() -> str:
    """Label and annotation prefix on objects the runner creates: the API group."""
    return api_group()


_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")

DocumentFormat = Literal["resource", "legacy", "other-group", "unknown"]
_KINDS = (EXPERIMENT_KIND, APPROVAL_KIND, RUN_REQUEST_KIND)


class ResourceError(ValueError):
    """A manifest does not have the shape Tremor expects."""


def document_format(data: dict[str, Any]) -> DocumentFormat:
    """``other-group`` is a Tremor resource whose apiVersion names another group."""
    value = data.get("apiVersion")
    if value == api_version():
        return "resource"
    if value == LEGACY_API_VERSION:
        return "legacy"
    if _other_group(data) is not None:
        return "other-group"
    return "unknown"


def _other_group(data: dict[str, Any]) -> str | None:
    value = data.get("apiVersion")
    if not isinstance(value, str) or data.get("kind") not in _KINDS:
        return None
    group, _, version = value.rpartition("/")
    if version != VERSION or "." not in group or group == api_group():
        return None
    return group


def other_group_message(data: dict[str, Any]) -> str:
    """Why a resource from another group is refused, and the two ways out."""
    return (
        f"apiVersion {data.get('apiVersion')} is in API group {_other_group(data)}, but this "
        f"Tremor uses {api_group()} (from ${API_GROUP_ENV}, else apiGroup in the tool config). "
        f"Set the group to match, or run tremor convert to move the file to {api_group()}"
    )


def retarget(manifest: dict[str, Any]) -> dict[str, Any]:
    """The same resource with its apiVersion moved to the configured group."""
    if _other_group(manifest) is None:
        raise ResourceError(
            f"only Tremor {VERSION} resources from another group can be moved, "
            f"not {manifest.get('apiVersion')!r}"
        )
    return {**manifest, "apiVersion": api_version()}


def retarget_text(text: str, group: str | None = None) -> str:
    """Move every Tremor resource in a YAML text to ``group`` (default: the configured one).

    Only the ``apiVersion`` lines change, so comments and layout are kept.
    """
    target = api_version(group)
    others = set()
    for doc in yaml.safe_load_all(text):
        if isinstance(doc, dict) and doc.get("kind") in _KINDS:
            value = doc.get("apiVersion")
            if (
                isinstance(value, str)
                and value != target
                and value.endswith(f"/{VERSION}")
                and "." in value.rpartition("/")[0]
            ):
                others.add(value)
    for value in sorted(others):
        pattern = re.compile(rf"^apiVersion:[ \t]*([\"']?){re.escape(value)}\1[ \t]*$", re.M)
        text = pattern.sub(f"apiVersion: {target}", text)
    return text


def _mapping(value: object, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ResourceError(f"{where} must be a mapping")
    return value


def to_flat(manifest: dict[str, Any]) -> dict[str, Any]:
    """Turn an Experiment resource into the flat document the schema validates.

    Only ``metadata.name`` is kept from the metadata: namespace, labels,
    annotations and server-set fields are Kubernetes' business, not the
    experiment's. ``status`` is ignored.
    """
    if manifest.get("kind") != EXPERIMENT_KIND:
        raise ResourceError(f"kind must be {EXPERIMENT_KIND}, not {manifest.get('kind')!r}")
    metadata = _mapping(manifest.get("metadata"), "metadata")
    if "description" in metadata:
        raise ResourceError(
            "metadata.description is not kept by Kubernetes; move it to spec.description"
        )
    name = metadata.get("name")
    if not isinstance(name, str) or not name:
        raise ResourceError("metadata.name is required")
    spec = dict(_mapping(manifest.get("spec"), "spec"))
    flat_meta: dict[str, Any] = {"name": name}
    if "description" in spec:
        flat_meta["description"] = spec.pop("description")
    for key in ("apiVersion", "kind", "metadata"):
        if key in spec:
            raise ResourceError(f"spec.{key} is not allowed; it belongs at the top level")
    return {
        "apiVersion": LEGACY_API_VERSION,
        "kind": EXPERIMENT_KIND,
        "metadata": flat_meta,
        **spec,
    }


def to_manifest(flat: dict[str, Any], *, namespace: str | None = None) -> dict[str, Any]:
    """Turn an old flat ``tremor/v1alpha1`` document into an Experiment resource."""
    if flat.get("apiVersion") != LEGACY_API_VERSION:
        raise ResourceError(
            f"only {LEGACY_API_VERSION} files can be converted, not {flat.get('apiVersion')!r}"
        )
    body = dict(flat)
    body.pop("apiVersion", None)
    body.pop("kind", None)
    old_meta = _mapping(body.pop("metadata", None), "metadata")
    metadata: dict[str, Any] = {"name": old_meta.get("name")}
    if namespace:
        metadata["namespace"] = namespace
    spec: dict[str, Any] = {}
    if old_meta.get("description") is not None:
        spec["description"] = old_meta["description"]
    spec.update(body)
    return {
        "apiVersion": api_version(),
        "kind": EXPERIMENT_KIND,
        "metadata": metadata,
        "spec": spec,
    }


def _canonical(value: Any, where: str) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ResourceError(f"{where}: {value!r} cannot be stored in Kubernetes")
        return int(value) if value.is_integer() else value
    if isinstance(value, dict):
        return {str(k): _canonical(v, f"{where}.{k}") for k, v in value.items()}
    if isinstance(value, list):
        return [_canonical(v, f"{where}[{i}]") for i, v in enumerate(value)]
    raise ResourceError(
        f"{where}: {value!r} is not a JSON value; quote it in the YAML so it stays a string"
    )


def spec_hash(name: str, spec: dict[str, Any]) -> str:
    """SHA-256 of the experiment's name and spec, independent of key order and YAML style."""
    body = {"name": name, "spec": _canonical(spec, "spec")}
    text = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Model(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", frozen=True
    )


DnsLabel = Annotated[str, StringConstraints(pattern=_DNS_LABEL.pattern)]
#: Room for an RSA 8192 signature, which carries the public key as well.
MAX_SIGNATURE_LENGTH = 8192
MAX_SIGNATURES = 10
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=253)]


#: How an approver was authenticated; see tremor.signed_approval.
Method = Literal["ssh", "console"]


class ApprovalSignature(_Model):
    approver: NonBlank
    method: Method = "ssh"
    signed_at: AwareDatetime
    #: An SSH signature, as ``ssh-keygen -Y sign`` writes it.
    signature: Annotated[str, StringConstraints(min_length=1, max_length=MAX_SIGNATURE_LENGTH)]


#: The most runs one on-demand approval may allow.
MAX_ON_DEMAND_RUNS = 1000


class OnDemand(_Model):
    """Lets other tools ask for runs of the approved spec; see :mod:`tremor.run_request`.

    Such an approval starts nothing itself. Both limits are part of what is signed.
    """

    max_runs: int = Field(ge=1, le=MAX_ON_DEMAND_RUNS)
    #: No run starts at or after this time.
    until: AwareDatetime

    def describe(self) -> str:
        runs = "1 run" if self.max_runs == 1 else f"up to {self.max_runs} runs"
        return f"{runs}, started before {self.until.isoformat().replace('+00:00', 'Z')}"


class ApprovalSpec(_Model):
    #: Name of the Experiment in the same namespace.
    experiment: DnsLabel
    #: spec_hash() of the Experiment as reviewed.
    spec_hash: Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
    approved_by: NonBlank
    approved_at: datetime | None = None
    note: str | None = Field(default=None, max_length=2000)
    on_demand: OnDemand | None = None
    #: Proof of who approved. The runner refuses an approval without one.
    signatures: list[ApprovalSignature] = Field(default_factory=list, max_length=MAX_SIGNATURES)


class ApprovalMeta(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    name: str
    namespace: str | None = None
    uid: str | None = None


class ExperimentApproval(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    metadata: ApprovalMeta
    spec: ApprovalSpec
    status: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_resource(cls, obj: dict[str, Any]) -> ExperimentApproval:
        if obj.get("kind", APPROVAL_KIND) != APPROVAL_KIND:
            raise ResourceError(f"kind must be {APPROVAL_KIND}")
        try:
            return cls.model_validate(obj)
        except ValidationError as exc:
            raise ResourceError(f"invalid {APPROVAL_KIND}: {exc}") from exc


#: How long a requester may be silent, in seconds, before its run stops.
DEFAULT_HEARTBEAT_SECONDS = 60
MIN_HEARTBEAT_SECONDS = 15
MAX_HEARTBEAT_SECONDS = 300
#: It ends up in reports, so it is one short plain line.
REQUESTED_BY_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9 ._:/@-]{0,99}$"


class RunRequestSpec(_Model):
    #: Name of the Experiment in the same namespace.
    experiment: DnsLabel
    #: Which tool asks, and for what. A claim: the API server's audit log has the account.
    requested_by: Annotated[str, StringConstraints(pattern=REQUESTED_BY_PATTERN)] | None = None
    heartbeat_seconds: int = Field(
        default=DEFAULT_HEARTBEAT_SECONDS, ge=MIN_HEARTBEAT_SECONDS, le=MAX_HEARTBEAT_SECONDS
    )
    #: Changed by the requester every few seconds. Only that it changes matters.
    heartbeat_at: AwareDatetime | None = None
    cancel: bool = False


class RunRequest(BaseModel):
    """Asks for one run that an on-demand approval allows; see :mod:`tremor.run_request`."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    metadata: ApprovalMeta
    spec: RunRequestSpec
    status: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_resource(cls, obj: dict[str, Any]) -> RunRequest:
        if obj.get("kind", RUN_REQUEST_KIND) != RUN_REQUEST_KIND:
            raise ResourceError(f"kind must be {RUN_REQUEST_KIND}")
        try:
            return cls.model_validate(obj)
        except ValidationError as exc:
            raise ResourceError(f"invalid {RUN_REQUEST_KIND}: {exc}") from exc


def run_request_manifest(
    experiment: str,
    *,
    name: str,
    namespace: str | None = None,
    requested_by: str | None = None,
    heartbeat_seconds: int | None = None,
) -> dict[str, Any]:
    """An ExperimentRunRequest, ready to create."""
    if not _DNS_LABEL.fullmatch(name):
        raise ResourceError(f"request name {name!r} must be a DNS label")
    spec: dict[str, Any] = {"experiment": experiment}
    if requested_by:
        spec["requestedBy"] = requested_by
    if heartbeat_seconds is not None:
        spec["heartbeatSeconds"] = heartbeat_seconds
    meta: dict[str, Any] = {"name": name}
    if namespace:
        meta["namespace"] = namespace
    doc = {"apiVersion": api_version(), "kind": RUN_REQUEST_KIND, "metadata": meta, "spec": spec}
    RunRequest.from_resource(doc)
    return doc


def default_approval_name(experiment: str, digest: str, now: datetime) -> str:
    """``<experiment>-<hash prefix>-<UTC minute>``: unique per approval, at most 63 characters."""
    stamp = now.strftime("%Y%m%d%H%M")
    return f"{experiment[:40].rstrip('-')}-{digest.removeprefix('sha256:')[:8]}-{stamp}"


def approval_manifest(
    experiment: dict[str, Any],
    *,
    approval_name: str,
    approved_by: str,
    note: str | None = None,
    namespace: str | None = None,
    approved_at: datetime | None = None,
    on_demand: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """An ExperimentApproval for this exact Experiment resource, ready to commit."""
    if not _DNS_LABEL.fullmatch(approval_name):
        raise ResourceError(f"approval name {approval_name!r} must be a DNS label")
    metadata = _mapping(experiment.get("metadata"), "metadata")
    name = str(metadata.get("name"))
    spec = _mapping(experiment.get("spec"), "spec")
    body: dict[str, Any] = {
        "experiment": name,
        "specHash": spec_hash(name, spec),
        "approvedBy": approved_by.strip(),
    }
    if approved_at is not None:
        body["approvedAt"] = approved_at.isoformat(timespec="seconds").replace("+00:00", "Z")
    if note:
        body["note"] = note
    if on_demand is not None:
        body["onDemand"] = dict(on_demand)
    meta: dict[str, Any] = {"name": approval_name}
    if namespace:
        meta["namespace"] = namespace
    doc = {"apiVersion": api_version(), "kind": APPROVAL_KIND, "metadata": meta, "spec": body}
    ExperimentApproval.from_resource(doc)
    return doc
