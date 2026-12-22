"""CustomResourceDefinitions for Experiment and ExperimentApproval.

Generated from :mod:`tremor.resources` for the configured API group (see
:mod:`tremor.apigroup`). ``tremor crds`` prints them. ``tremor manifests``
refreshes the checked-in copies in deploy/crds and in the Helm chart's
files/crds. The chart reads the API group from those files, so it never spells
the group out itself.

The Experiment schema checks only the top-level shape. Tremor validates the rest
itself, with the same code ``tremor validate`` runs, and the runner reports any
problem in the Experiment's status. Keeping one validator avoids two copies of
the rules drifting apart. The ExperimentApproval schema is complete, and an
approval cannot be edited once created.
"""

from __future__ import annotations

from typing import Any, get_args

from tremor.resources import (
    APPROVAL_KIND,
    APPROVAL_PLURAL,
    EXPERIMENT_KIND,
    EXPERIMENT_PLURAL,
    VERSION,
    api_group,
)

_OPEN = {"type": "object", "x-kubernetes-preserve-unknown-fields": True}
_NAME_RULES = [
    {
        "rule": "self.metadata.name.size() <= 63",
        "message": "metadata.name must be at most 63 characters (a DNS label)",
    },
    {
        "rule": "!self.metadata.name.contains('.')",
        "message": "metadata.name must be a DNS label, without dots",
    },
]


def _fault_types() -> list[str]:
    from tremor.schema import Fault

    union = get_args(Fault)[0]
    return [get_args(model.model_fields["type"].annotation)[0] for model in get_args(union)]


def _crd(
    kind: str,
    plural: str,
    short: list[str],
    schema: dict[str, Any],
    columns: list[dict[str, Any]],
    group: str | None,
) -> dict[str, Any]:
    group = group or api_group()
    return {
        "apiVersion": "apiextensions.k8s.io/v1",
        "kind": "CustomResourceDefinition",
        "metadata": {"name": f"{plural}.{group}"},
        "spec": {
            "group": group,
            "scope": "Namespaced",
            "names": {
                "kind": kind,
                "listKind": f"{kind}List",
                "plural": plural,
                "singular": kind.lower(),
                "shortNames": short,
                "categories": ["tremor"],
            },
            "versions": [
                {
                    "name": VERSION,
                    "served": True,
                    "storage": True,
                    "subresources": {"status": {}},
                    "additionalPrinterColumns": columns,
                    "schema": {"openAPIV3Schema": schema},
                }
            ],
        },
    }


def experiment_crd(group: str | None = None) -> dict[str, Any]:
    spec = {
        **_OPEN,
        "description": "The experiment: the same fields as a tremor/v1alpha1 file's body.",
        "required": ["hypothesis", "fault", "blastRadius", "duration"],
        "properties": {
            "description": {"type": "string"},
            "hypothesis": {"type": "string", "minLength": 1},
            "fault": {
                **_OPEN,
                "required": ["type"],
                "properties": {"type": {"type": "string", "enum": _fault_types()}},
            },
            "blastRadius": dict(_OPEN),
            "nodes": dict(_OPEN),
            "steadyState": dict(_OPEN),
            "abortConditions": {"type": "array", "items": dict(_OPEN)},
            "restore": dict(_OPEN),
            "duration": {"x-kubernetes-int-or-string": True},
            "schedule": {
                **_OPEN,
                "description": "Run it again on a cron schedule. One approval covers every run.",
                "required": ["cron"],
                "properties": {
                    "cron": {"type": "string", "maxLength": 200},
                    "timeZone": {"type": "string"},
                    "until": {"type": "string", "format": "date"},
                    "startingDeadlineSeconds": {"type": "integer"},
                },
            },
        },
    }
    schema = {
        "type": "object",
        "required": ["spec"],
        "x-kubernetes-validations": _NAME_RULES,
        "properties": {
            "apiVersion": {"type": "string"},
            "kind": {"type": "string"},
            "metadata": {"type": "object"},
            "spec": spec,
            "status": {
                **_OPEN,
                "description": "Written by the Tremor runner only.",
            },
        },
    }
    columns = [
        {"name": "Fault", "type": "string", "jsonPath": ".spec.fault.type"},
        {"name": "Target", "type": "string", "jsonPath": ".spec.blastRadius.namespace"},
        {"name": "Phase", "type": "string", "jsonPath": ".status.phase"},
        {"name": "Verdict", "type": "string", "jsonPath": ".status.lastRun.verdict"},
        {"name": "Next run", "type": "string", "jsonPath": ".status.nextRunAt"},
        {"name": "Age", "type": "date", "jsonPath": ".metadata.creationTimestamp"},
    ]
    return _crd(EXPERIMENT_KIND, EXPERIMENT_PLURAL, ["texp"], schema, columns, group)


def approval_crd(group: str | None = None) -> dict[str, Any]:
    spec = {
        "type": "object",
        "required": ["experiment", "specHash", "approvedBy"],
        "x-kubernetes-validations": [
            {"rule": "self == oldSelf", "message": "approvals cannot be changed; create a new one"}
        ],
        "properties": {
            "experiment": {
                "type": "string",
                "description": "Name of the Experiment in the same namespace.",
                "maxLength": 63,
                "pattern": "^[a-z0-9]([-a-z0-9]*[a-z0-9])?$",
            },
            "specHash": {
                "type": "string",
                "description": "Hash of the Experiment as reviewed; tremor approve --as-resource.",
                "pattern": "^sha256:[0-9a-f]{64}$",
            },
            "approvedBy": {"type": "string", "minLength": 1, "maxLength": 253},
            "approvedAt": {"type": "string", "format": "date-time"},
            "note": {"type": "string", "maxLength": 2000},
        },
    }
    schema = {
        "type": "object",
        "required": ["spec"],
        "properties": {
            "apiVersion": {"type": "string"},
            "kind": {"type": "string"},
            "metadata": {"type": "object"},
            "spec": spec,
            "status": {**_OPEN, "description": "Written by the Tremor runner only."},
        },
    }
    columns = [
        {"name": "Experiment", "type": "string", "jsonPath": ".spec.experiment"},
        {"name": "Approved by", "type": "string", "jsonPath": ".spec.approvedBy"},
        {"name": "Phase", "type": "string", "jsonPath": ".status.phase"},
        {"name": "Age", "type": "date", "jsonPath": ".metadata.creationTimestamp"},
    ]
    return _crd(APPROVAL_KIND, APPROVAL_PLURAL, ["tapr"], schema, columns, group)


def all_crds(group: str | None = None) -> dict[str, dict[str, Any]]:
    """File name in deploy/crds (and the chart's files/crds) to CRD."""
    return {
        f"{EXPERIMENT_PLURAL}.yaml": experiment_crd(group),
        f"{APPROVAL_PLURAL}.yaml": approval_crd(group),
    }
