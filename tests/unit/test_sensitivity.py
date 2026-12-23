from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tremor import cli
from tremor.runner import RunResult

LEVELS = {"public", "conditional", "internal"}
KEY = "x-tremor-sensitivity"
SCHEMA_FILE = Path(__file__).resolve().parents[2] / "schemas" / "report.schema.json"


def _schema() -> dict[str, Any]:
    return RunResult.model_json_schema(by_alias=True, mode="serialization")


def _walk(node: Any, defs: dict[str, Any], path: str = "") -> list[tuple[str, dict[str, Any]]]:
    """Every (path, property schema) pair, following $ref and arrays."""
    found: list[tuple[str, dict[str, Any]]] = []
    if not isinstance(node, dict):
        return found
    if "$ref" in node:
        return _walk(defs[node["$ref"].rsplit("/", 1)[1]], defs, path)
    for key in ("anyOf", "allOf"):
        for sub in node.get(key, []):
            found += _walk(sub, defs, path)
    if "items" in node:
        found += _walk(node["items"], defs, path)
    for name, prop in node.get("properties", {}).items():
        sub_path = f"{path}.{name}" if path else name
        found.append((sub_path, prop))
        found += _walk(prop, defs, sub_path)
    return found


def test_every_top_level_field_has_a_sensitivity_level() -> None:
    props = _schema()["properties"]
    missing = [n for n, p in props.items() if p.get(KEY) not in LEVELS]
    assert not missing, f"fields without {KEY}: {missing}"


@pytest.mark.parametrize(
    ("field", "level"),
    [
        ("verdict", "public"),
        ("fileHash", "public"),
        ("symptoms", "public"),
        ("context", "conditional"),
        ("clusterUid", "conditional"),
        ("abortReason", "internal"),
        ("haltNote", "internal"),
        ("error", "internal"),
    ],
)
def test_top_level_levels(field: str, level: str) -> None:
    assert _schema()["properties"][field][KEY] == level


def test_free_text_and_address_fields_are_never_public() -> None:
    schema = _schema()
    pairs = _walk(schema, schema.get("$defs", {}))
    risky = {"url", "query", "detail", "allowedHosts", "abortReason", "haltNote", "error"}
    risky.add("details")  # may hold network addresses
    leaves = [(p, s) for p, s in pairs if p.rsplit(".", 1)[-1] in risky]
    assert leaves
    bad = [p for p, s in leaves if s.get(KEY) != "internal"]
    assert not bad, f"risky fields not marked internal: {bad}"


def test_schema_command_prints_the_schema(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["schema"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == json.loads(json.dumps(_schema()))


def test_committed_schema_file_is_current() -> None:
    assert SCHEMA_FILE.exists(), "run: tremor schema > schemas/report.schema.json"
    committed = json.loads(SCHEMA_FILE.read_text(encoding="utf-8"))
    assert committed == json.loads(json.dumps(_schema()))
