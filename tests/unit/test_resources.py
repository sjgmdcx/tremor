"""Experiment manifests in the Kubernetes resource shape, and the old flat format."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from tremor import resources
from tremor.resources import (
    API_VERSION,
    GROUP,
    LEGACY_API_VERSION,
    VERSION,
    ExperimentApproval,
    ResourceError,
    approval_manifest,
    document_format,
    spec_hash,
    to_flat,
    to_manifest,
)
from tremor.schema import PodDeleteFault, load_experiment, parse_experiment


def _manifest(valid_yaml: str) -> dict[str, object]:
    return to_manifest(yaml.safe_load(valid_yaml))


def test_group_lives_in_one_place() -> None:
    assert GROUP == "tremor.sjgmdcx.github.io"
    assert VERSION == "v1alpha1"
    assert API_VERSION == f"{GROUP}/{VERSION}"
    assert LEGACY_API_VERSION == "tremor/v1alpha1"
    # A CRD group must be a DNS name with at least one dot.
    assert "." in GROUP


def test_to_manifest_moves_body_under_spec(valid_yaml: str) -> None:
    manifest = _manifest(valid_yaml)

    assert manifest["apiVersion"] == API_VERSION
    assert manifest["kind"] == "Experiment"
    assert manifest["metadata"] == {"name": "demo-survives-pod-loss"}
    spec = manifest["spec"]
    assert isinstance(spec, dict)
    assert spec["description"] == "One pod of the demo app is deleted."
    assert spec["fault"] == {"type": "pod-delete", "gracePeriodSeconds": 0}
    assert spec["duration"] == "30s"
    assert "apiVersion" not in spec
    assert "metadata" not in spec


def test_to_manifest_can_set_namespace(valid_yaml: str) -> None:
    manifest = to_manifest(yaml.safe_load(valid_yaml), namespace="tremor-system")
    assert manifest["metadata"] == {"name": "demo-survives-pod-loss", "namespace": "tremor-system"}


def test_to_manifest_refuses_non_legacy_input() -> None:
    with pytest.raises(ResourceError, match="tremor/v1alpha1"):
        to_manifest({"apiVersion": API_VERSION, "kind": "Experiment"})


def test_round_trip_parses_to_the_same_experiment(valid_yaml: str) -> None:
    legacy = parse_experiment(valid_yaml)
    current = parse_experiment(yaml.safe_dump(_manifest(valid_yaml)))
    assert current == legacy
    assert isinstance(current.fault, PodDeleteFault)
    assert current.metadata.description == "One pod of the demo app is deleted."


def test_to_flat_keeps_only_name_from_metadata(valid_yaml: str) -> None:
    manifest = _manifest(valid_yaml)
    manifest["metadata"] = {
        "name": "demo-survives-pod-loss",
        "namespace": "tremor-system",
        "labels": {"team": "payments"},
        "annotations": {"argocd.argoproj.io/sync-wave": "1"},
        "uid": "abc",
        "resourceVersion": "42",
        "generation": 3,
        "managedFields": [{"manager": "kubectl"}],
    }
    flat = to_flat(manifest)
    assert flat["metadata"] == {
        "name": "demo-survives-pod-loss",
        "description": "One pod of the demo app is deleted.",
    }
    assert flat["apiVersion"] == LEGACY_API_VERSION


def test_manifest_with_status_still_parses(valid_yaml: str) -> None:
    manifest = _manifest(valid_yaml)
    manifest["status"] = {"phase": "Succeeded"}
    assert parse_experiment(yaml.safe_dump(manifest)).metadata.name == "demo-survives-pod-loss"


def test_description_in_metadata_points_to_spec(valid_yaml: str) -> None:
    manifest = _manifest(valid_yaml)
    manifest["metadata"] = {"name": "x", "description": "old place"}
    with pytest.raises(ResourceError, match=r"spec\.description"):
        to_flat(manifest)


def test_manifest_needs_spec_mapping(valid_yaml: str) -> None:
    manifest = _manifest(valid_yaml)
    manifest["spec"] = ["not", "a", "mapping"]
    with pytest.raises(ResourceError, match="spec"):
        to_flat(manifest)


def test_manifest_needs_metadata_name(valid_yaml: str) -> None:
    manifest = _manifest(valid_yaml)
    manifest["metadata"] = {"namespace": "x"}
    with pytest.raises(ResourceError, match=r"metadata\.name"):
        to_flat(manifest)


def test_unknown_spec_key_is_refused(valid_yaml: str) -> None:
    manifest = _manifest(valid_yaml)
    spec = manifest["spec"]
    assert isinstance(spec, dict)
    spec["surprise"] = True
    with pytest.raises(ValidationError):
        parse_experiment(yaml.safe_dump(manifest))


def test_wrong_kind_is_refused(valid_yaml: str) -> None:
    manifest = _manifest(valid_yaml)
    manifest["kind"] = "ExperimentApproval"
    with pytest.raises(ResourceError, match="kind"):
        to_flat(manifest)


@pytest.mark.parametrize(
    ("api_version", "expected"),
    [(API_VERSION, "resource"), (LEGACY_API_VERSION, "legacy"), ("tremor/v9", "unknown")],
)
def test_document_format(api_version: str, expected: str) -> None:
    assert document_format({"apiVersion": api_version}) == expected


def test_load_experiment_reads_a_manifest_file(tmp_path: Path, valid_yaml: str) -> None:
    path = tmp_path / "exp.yaml"
    path.write_text(yaml.safe_dump(_manifest(valid_yaml)), encoding="utf-8")
    assert load_experiment(path).metadata.name == "demo-survives-pod-loss"


# --- spec hash -------------------------------------------------------------------


def test_spec_hash_ignores_key_order_and_formatting(valid_yaml: str) -> None:
    spec = _manifest(valid_yaml)["spec"]
    assert isinstance(spec, dict)
    reordered = dict(reversed(list(spec.items())))
    assert spec_hash("demo", spec) == spec_hash("demo", reordered)
    assert spec_hash("demo", spec).startswith("sha256:")
    assert len(spec_hash("demo", spec)) == len("sha256:") + 64


def test_spec_hash_changes_with_any_edit(valid_yaml: str) -> None:
    spec = _manifest(valid_yaml)["spec"]
    assert isinstance(spec, dict)
    edited = {**spec, "duration": "31s"}
    assert spec_hash("demo", spec) != spec_hash("demo", edited)


def test_spec_hash_binds_the_name(valid_yaml: str) -> None:
    spec = _manifest(valid_yaml)["spec"]
    assert isinstance(spec, dict)
    assert spec_hash("demo", spec) != spec_hash("other", spec)


def test_spec_hash_treats_whole_floats_as_integers() -> None:
    # The API server stores numbers as JSON, so 1.0 written in YAML comes back as 1.
    assert spec_hash("demo", {"x": 1.0, "y": [2.0]}) == spec_hash("demo", {"x": 1, "y": [2]})
    assert spec_hash("demo", {"x": 0.05}) != spec_hash("demo", {"x": 0})


def test_spec_hash_refuses_values_that_are_not_json() -> None:
    import datetime

    with pytest.raises(ResourceError, match="quote"):
        spec_hash("demo", {"when": datetime.date(2026, 12, 21)})


# --- approvals -------------------------------------------------------------------


def test_approval_manifest_is_valid(valid_yaml: str) -> None:
    manifest = _manifest(valid_yaml)
    doc = approval_manifest(
        manifest,
        approval_name="demo-survives-pod-loss-1",
        approved_by="alice",
        note="reviewed in standup",
        namespace="tremor-system",
    )
    assert doc["apiVersion"] == API_VERSION
    assert doc["kind"] == "ExperimentApproval"
    assert doc["metadata"] == {"name": "demo-survives-pod-loss-1", "namespace": "tremor-system"}
    approval = ExperimentApproval.from_resource(doc)
    spec = manifest["spec"]
    assert isinstance(spec, dict)
    assert approval.spec.experiment == "demo-survives-pod-loss"
    assert approval.spec.spec_hash == spec_hash("demo-survives-pod-loss", spec)
    assert approval.spec.approved_by == "alice"
    assert approval.spec.note == "reviewed in standup"


def test_approval_needs_a_sha256_hash() -> None:
    with pytest.raises(ResourceError):
        ExperimentApproval.from_resource(
            {
                "apiVersion": API_VERSION,
                "kind": "ExperimentApproval",
                "metadata": {"name": "a"},
                "spec": {"experiment": "demo", "specHash": "md5:abc", "approvedBy": "alice"},
            }
        )


def test_approval_needs_an_approver() -> None:
    with pytest.raises(ResourceError):
        ExperimentApproval.from_resource(
            {
                "apiVersion": API_VERSION,
                "kind": "ExperimentApproval",
                "metadata": {"name": "a"},
                "spec": {"experiment": "demo", "specHash": "sha256:" + "0" * 64, "approvedBy": " "},
            }
        )


def test_approval_name_must_be_a_dns_label() -> None:
    with pytest.raises(ResourceError, match="name"):
        approval_manifest(
            {"metadata": {"name": "demo"}, "spec": {}},
            approval_name="Not_Valid",
            approved_by="alice",
        )


def test_module_names_every_kind_and_plural() -> None:
    assert resources.EXPERIMENT_KIND == "Experiment"
    assert resources.EXPERIMENT_PLURAL == "experiments"
    assert resources.APPROVAL_KIND == "ExperimentApproval"
    assert resources.APPROVAL_PLURAL == "experimentapprovals"
