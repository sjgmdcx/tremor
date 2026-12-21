"""Experiments and approvals as Kubernetes resources.

An experiment manifest has the usual Kubernetes shape, so Flux or Argo CD can
deliver it like any other manifest:

.. code-block:: yaml

    apiVersion: tremor.sjgmdcx.github.io/v1alpha1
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

An ``ExperimentApproval`` approves one exact spec, by hash, for one run. The hash
covers the experiment's name and its spec as JSON with sorted keys, so it is the
same whether it is worked out from a file or from the object the API server
returns.

The API group is set here and nowhere else. Change :data:`GROUP` and run
``tremor crds --write`` to regenerate the CRD manifests.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from pydantic.alias_generators import to_camel

#: The API group for Tremor's custom resources. Needs confirming before release.
# UPDATE BEFORE REUSE: this group belongs to the sjgmdcx project. Anyone who runs, forks or
# reuses Tremor must change it to a DNS name they control, then run `make crds`, which
# regenerates deploy/crds/ and the Helm chart's copy. The chart reads the group from there.
GROUP = "tremor.sjgmdcx.github.io"
VERSION = "v1alpha1"
API_VERSION = f"{GROUP}/{VERSION}"
#: The flat file format from before experiments were resources.
LEGACY_API_VERSION = "tremor/v1alpha1"

EXPERIMENT_KIND = "Experiment"
EXPERIMENT_PLURAL = "experiments"
APPROVAL_KIND = "ExperimentApproval"
APPROVAL_PLURAL = "experimentapprovals"

#: Label and annotation prefix on objects the runner creates.
LABEL_PREFIX = GROUP

_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")

DocumentFormat = Literal["resource", "legacy", "unknown"]


class ResourceError(ValueError):
    """A manifest does not have the shape Tremor expects."""


def document_format(data: dict[str, Any]) -> DocumentFormat:
    api_version = data.get("apiVersion")
    if api_version == API_VERSION:
        return "resource"
    if api_version == LEGACY_API_VERSION:
        return "legacy"
    return "unknown"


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
        "apiVersion": API_VERSION,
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
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=253)]


class ApprovalSpec(_Model):
    #: Name of the Experiment in the same namespace.
    experiment: DnsLabel
    #: spec_hash() of the Experiment as reviewed.
    spec_hash: Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
    approved_by: NonBlank
    approved_at: datetime | None = None
    note: str | None = Field(default=None, max_length=2000)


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


def approval_manifest(
    experiment: dict[str, Any],
    *,
    approval_name: str,
    approved_by: str,
    note: str | None = None,
    namespace: str | None = None,
    approved_at: datetime | None = None,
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
        body["approvedAt"] = approved_at.isoformat().replace("+00:00", "Z")
    if note:
        body["note"] = note
    meta: dict[str, Any] = {"name": approval_name}
    if namespace:
        meta["namespace"] = namespace
    doc = {"apiVersion": API_VERSION, "kind": APPROVAL_KIND, "metadata": meta, "spec": body}
    ExperimentApproval.from_resource(doc)
    return doc
