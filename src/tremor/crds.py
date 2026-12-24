"""CustomResourceDefinitions for Experiment, ExperimentApproval and ExperimentRunRequest.

Generated from :mod:`tremor.resources` for the configured API group (see
:mod:`tremor.apigroup`). ``tremor crds`` prints them. ``tremor manifests``
refreshes the checked-in copies in deploy/crds and in the Helm chart's
files/crds. The chart reads the API group from those files, so it never spells
the group out itself.

The Experiment schema checks only the top-level shape. Tremor validates the rest
itself, with the same code ``tremor validate`` runs, and the runner reports any
problem in the Experiment's status. Keeping one validator avoids two copies of
the rules drifting apart. The ExperimentApproval schema is complete, and an
approval cannot be edited once created, except to add a signature. A run request is complete
too, and takes only a heartbeat and a cancellation after that.
"""

from __future__ import annotations

from typing import Any

from tremor.resources import (
    APPROVAL_KIND,
    APPROVAL_PLURAL,
    DEFAULT_HEARTBEAT_SECONDS,
    EXPERIMENT_KIND,
    EXPERIMENT_PLURAL,
    MAX_HEARTBEAT_SECONDS,
    MAX_ON_DEMAND_RUNS,
    MAX_SIGNATURE_LENGTH,
    MAX_SIGNATURES,
    MIN_HEARTBEAT_SECONDS,
    REQUESTED_BY_PATTERN,
    RUN_REQUEST_KIND,
    RUN_REQUEST_PLURAL,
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

_FIXED = "approvals cannot be changed, only signed; create a new one"
#: Everything a signature covers stays as it is.
_UNCHANGED = " && ".join(
    [f"self.{f} == oldSelf.{f}" for f in ("experiment", "specHash", "approvedBy")]
    + [
        f"has(self.{f}) == has(oldSelf.{f}) && (!has(self.{f}) || self.{f} == oldSelf.{f})"
        for f in ("approvedAt", "note", "onDemand")
    ]
)
_SIGNATURES_KEPT = (
    "!has(oldSelf.signatures) || (has(self.signatures) && oldSelf.signatures.all(o, "
    "self.signatures.exists(n, n.approver == o.approver)))"
)


def _fault_types() -> list[str]:
    from tremor.schema import FAULT_MODELS

    return list(FAULT_MODELS)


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
                "description": "Run it again, by cron or at random times. One approval covers all.",
                "properties": {
                    "cron": {"type": "string", "maxLength": 200},
                    "random": dict(_OPEN),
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
            {"rule": _UNCHANGED, "message": _FIXED},
            {"rule": _SIGNATURES_KEPT, "message": "signatures cannot be removed"},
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
            "onDemand": {
                "type": "object",
                "description": "Let other tools ask for runs with an ExperimentRunRequest. The "
                "approval starts nothing itself.",
                "required": ["maxRuns", "until"],
                "properties": {
                    "maxRuns": {"type": "integer", "minimum": 1, "maximum": MAX_ON_DEMAND_RUNS},
                    "until": {
                        "type": "string",
                        "format": "date-time",
                        "description": "No run starts at or after this time.",
                    },
                },
            },
            "signatures": {
                "type": "array",
                "description": "Proof of who approved. The runner refuses an approval without "
                "one; tremor approve --as-resource --sign-with KEY.",
                "maxItems": MAX_SIGNATURES,
                "x-kubernetes-list-type": "map",
                "x-kubernetes-list-map-keys": ["approver"],
                "items": {
                    "type": "object",
                    "required": ["approver", "signedAt", "signature"],
                    "x-kubernetes-validations": [
                        {"rule": "self == oldSelf", "message": "a signature cannot be changed"}
                    ],
                    "properties": {
                        "approver": {"type": "string", "minLength": 1, "maxLength": 253},
                        "method": {"type": "string", "enum": ["ssh", "console"], "default": "ssh"},
                        "signedAt": {"type": "string", "format": "date-time"},
                        "signature": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": MAX_SIGNATURE_LENGTH,
                        },
                    },
                },
            },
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


def run_request_crd(group: str | None = None) -> dict[str, Any]:
    fixed = " && ".join(
        [
            "self.experiment == oldSelf.experiment",
            "self.heartbeatSeconds == oldSelf.heartbeatSeconds",
            "has(self.requestedBy) == has(oldSelf.requestedBy)",
            "(!has(self.requestedBy) || self.requestedBy == oldSelf.requestedBy)",
        ]
    )
    spec = {
        "type": "object",
        "description": "Asks for one run of an Experiment that has a signed approval with "
        "onDemand. It cannot approve or change anything.",
        "required": ["experiment"],
        "x-kubernetes-validations": [
            {
                "rule": fixed,
                "message": "a run request takes only heartbeatAt and cancel; create a new one",
            },
            {
                "rule": "!oldSelf.cancel || self.cancel",
                "message": "a cancelled run request stays cancelled; create a new one",
            },
        ],
        "properties": {
            "experiment": {
                "type": "string",
                "description": "Name of the Experiment in the same namespace.",
                "maxLength": 63,
                "pattern": "^[a-z0-9]([-a-z0-9]*[a-z0-9])?$",
            },
            "requestedBy": {
                "type": "string",
                "description": "Which tool asks. Shown in reports, and not checked.",
                "maxLength": 100,
                "pattern": REQUESTED_BY_PATTERN,
            },
            "heartbeatSeconds": {
                "type": "integer",
                "description": "How long heartbeatAt may stay the same before the run stops.",
                "minimum": MIN_HEARTBEAT_SECONDS,
                "maximum": MAX_HEARTBEAT_SECONDS,
                "default": DEFAULT_HEARTBEAT_SECONDS,
            },
            "heartbeatAt": {
                "type": "string",
                "format": "date-time",
                "description": "Set it to the time now, every few seconds, for as long as you "
                "want the run.",
            },
            "cancel": {
                "type": "boolean",
                "description": "Set it to true to stop the run and restore.",
                "default": False,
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
            "status": {**_OPEN, "description": "Written by the Tremor runner only."},
        },
    }
    columns = [
        {"name": "Experiment", "type": "string", "jsonPath": ".spec.experiment"},
        {"name": "Requested by", "type": "string", "jsonPath": ".spec.requestedBy"},
        {"name": "Phase", "type": "string", "jsonPath": ".status.phase"},
        {"name": "Passed", "type": "boolean", "jsonPath": ".status.passed"},
        {"name": "Age", "type": "date", "jsonPath": ".metadata.creationTimestamp"},
    ]
    return _crd(RUN_REQUEST_KIND, RUN_REQUEST_PLURAL, ["treq"], schema, columns, group)


def all_crds(group: str | None = None) -> dict[str, dict[str, Any]]:
    """File name in deploy/crds (and the chart's files/crds) to CRD."""
    return {
        f"{EXPERIMENT_PLURAL}.yaml": experiment_crd(group),
        f"{APPROVAL_PLURAL}.yaml": approval_crd(group),
        f"{RUN_REQUEST_PLURAL}.yaml": run_request_crd(group),
    }
