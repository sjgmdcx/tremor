"""The CRD manifests are generated from tremor.resources and kept in deploy/crds."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from tremor import crds
from tremor.apigroup import API_GROUP_ENV, reset_cache
from tremor.cli import main
from tremor.resources import VERSION, api_group, api_version

ROOT = Path(__file__).resolve().parents[2]


def _version(crd: dict[str, Any]) -> dict[str, Any]:
    (version,) = crd["spec"]["versions"]
    assert isinstance(version, dict)
    return version


def test_experiment_crd_uses_the_group() -> None:
    crd = crds.experiment_crd()
    assert crd["apiVersion"] == "apiextensions.k8s.io/v1"
    assert crd["metadata"]["name"] == f"experiments.{api_group()}"
    assert crd["spec"]["group"] == api_group()
    assert crd["spec"]["scope"] == "Namespaced"
    assert crd["spec"]["names"]["kind"] == "Experiment"
    version = _version(crd)
    assert version["name"] == VERSION
    assert version["served"] is True
    assert version["storage"] is True
    assert version["subresources"] == {"status": {}}


def test_experiment_crd_requires_the_core_fields() -> None:
    spec = _version(crds.experiment_crd())["schema"]["openAPIV3Schema"]["properties"]["spec"]
    assert set(spec["required"]) == {"hypothesis", "fault", "blastRadius", "duration"}
    assert spec["properties"]["duration"]["x-kubernetes-int-or-string"] is True
    fault_types = spec["properties"]["fault"]["properties"]["type"]["enum"]
    assert "pod-delete" in fault_types
    assert "control-plane-stop" in fault_types
    # Tremor validates the rest itself and reports problems in status.
    assert spec["x-kubernetes-preserve-unknown-fields"] is True


def test_experiment_crd_limits_the_name_to_a_dns_label() -> None:
    root = _version(crds.experiment_crd())["schema"]["openAPIV3Schema"]
    rules = [v["rule"] for v in root["x-kubernetes-validations"]]
    assert any("size() <= 63" in rule for rule in rules)


def test_approval_crd_is_immutable_and_structured() -> None:
    crd = crds.approval_crd()
    assert crd["metadata"]["name"] == f"experimentapprovals.{api_group()}"
    spec = _version(crd)["schema"]["openAPIV3Schema"]["properties"]["spec"]
    assert set(spec["required"]) == {"experiment", "specHash", "approvedBy"}
    assert spec["properties"]["specHash"]["pattern"] == "^sha256:[0-9a-f]{64}$"
    messages = [v["message"] for v in spec["x-kubernetes-validations"]]
    assert "approvals cannot be changed, only signed; create a new one" in messages


def test_signatures_are_kept_apart_by_approver() -> None:
    """So a second approver's signature is added, and never overwrites the first."""
    spec = _version(crds.approval_crd())["schema"]["openAPIV3Schema"]["properties"]["spec"]
    signatures = spec["properties"]["signatures"]
    assert signatures["x-kubernetes-list-type"] == "map"
    assert signatures["x-kubernetes-list-map-keys"] == ["approver"]
    item = signatures["items"]
    assert set(item["required"]) == {"approver", "signedAt", "signature"}
    assert item["properties"]["method"] == {
        "type": "string",
        "enum": ["ssh", "console"],
        "default": "ssh",
    }


def test_crds_use_the_configured_group(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(API_GROUP_ENV, "chaos.acme.example")
    reset_cache()
    for crd in crds.all_crds().values():
        assert crd["spec"]["group"] == "chaos.acme.example"
        assert crd["metadata"]["name"].endswith(".chaos.acme.example")


def test_crds_can_be_built_for_any_group() -> None:
    crd = crds.experiment_crd(group="tremor.acme.example")
    assert crd["metadata"]["name"] == "experiments.tremor.acme.example"


def _checked_in_group() -> str:
    crd = yaml.safe_load((ROOT / "deploy/crds/experiments.yaml").read_text(encoding="utf-8"))
    return str(crd["spec"]["group"])


def test_checked_in_crds_are_current() -> None:
    # For the group the files declare, so a fork that set its own group passes too.
    for filename, crd in crds.all_crds(_checked_in_group()).items():
        path = ROOT / "deploy" / "crds" / filename
        assert path.exists(), f"missing {path}; run: uv run tremor manifests"
        on_disk = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert on_disk == crd, f"{path} is stale; run: uv run tremor manifests"


def test_cli_prints_the_crds(capsys: Any) -> None:
    assert main(["crds"]) == 0
    docs = list(yaml.safe_load_all(capsys.readouterr().out))
    assert [d["spec"]["names"]["kind"] for d in docs] == [
        "Experiment",
        "ExperimentApproval",
        "ExperimentRunRequest",
    ]


def test_cli_writes_the_crds(tmp_path: Path) -> None:
    assert main(["crds", "--write", str(tmp_path)]) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(crds.all_crds())


def test_example_manifests_use_the_current_api_version() -> None:
    for path in (ROOT / "examples").rglob("*.tremor.yaml"):
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert doc["apiVersion"] == api_version(_checked_in_group()), f"{path} is stale"
