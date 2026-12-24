"""JSON Schemas of what the Go runner reads, generated from the Pydantic models.

The models stay the one place where a field, its type and its bounds are written down.
``tremor manifests`` writes the schemas into the Go runner's source, which embeds them, and
CI fails if they are stale. Rules that compare one field with another do not fit in a
schema: the Go runner has those in code (``runner-go/internal/spec/rules.go``), and the unit
tests hold both validators to the same answers.

The schemas are rewritten a little, so that a validator can say what is wrong with one field
instead of listing every alternative that did not match.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel

GO_SCHEMA_DIR = Path("runner-go/internal/spec/schemas")

#: Read by a validator that turns text such as ``2m`` into seconds.
_DURATIONS = {
    ("Experiment", "duration"),
    ("PrometheusRange", "window"),
    ("PrometheusRange", "step"),
}
#: Words for people. ``default`` as well: the Go code has the defaults it needs.
_DROPPED = {"title", "description", "default", "discriminator"}


def _null_or(schema: dict[str, Any]) -> dict[str, Any]:
    return {"if": {"type": "null"}, "else": schema}


def _by_type(schema: dict[str, Any]) -> dict[str, Any]:
    """A union told apart by ``type``: only the branch that ``type`` names is looked at."""
    mapping: dict[str, str] = schema["discriminator"]["mapping"]
    return {
        "type": "object",
        "required": ["type"],
        "properties": {"type": {"enum": sorted(mapping)}},
        "allOf": [
            {
                "if": {"properties": {"type": {"const": name}}, "required": ["type"]},
                "then": {"$ref": ref},
            }
            for name, ref in sorted(mapping.items())
        ],
    }


def _simplify(node: Any) -> Any:
    if isinstance(node, list):
        return [_simplify(item) for item in node]
    if not isinstance(node, dict):
        return node
    if "discriminator" in node:
        return _by_type(node)
    choices = node.get("anyOf") or node.get("oneOf")
    if choices is not None:
        kinds = [c for c in choices if c != {"type": "null"}]
        if len(kinds) == 1 and len(choices) == 2:
            return _null_or(_simplify(kinds[0]))
        text, mapping = kinds  # a name, or a mapping with more to say
        return {
            "type": ["string", "object"],
            "if": {"type": "object"},
            "then": _simplify(mapping),
            "else": _simplify(text),
        }
    kept = {}
    for key, value in node.items():
        if key in _DROPPED or key.startswith("x-tremor"):
            continue
        # Dates have more than one accepted form, so the code reads them.
        if key == "format":
            continue
        if key in {"properties", "$defs", "patternProperties"}:
            kept[key] = {name: _simplify(schema) for name, schema in value.items()}
        else:
            kept[key] = _simplify(value)
    return kept


def _schema(model: type[BaseModel]) -> dict[str, Any]:
    raw = model.model_json_schema(by_alias=True)
    for name, field in _DURATIONS:
        owner = raw if model.__name__ == name else raw.get("$defs", {}).get(name)
        if owner is not None:
            owner["properties"][field] = {"type": ["integer", "string"]}
    simplified: dict[str, Any] = _simplify(raw)
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", **simplified}


def schema_files() -> dict[Path, str]:
    """Repository-relative path to the text it should hold."""
    from tremor.resources import ExperimentApproval, RunRequest
    from tremor.schema import Experiment
    from tremor.toolconfig import ToolConfig

    models: dict[str, type[BaseModel]] = {
        "experiment": Experiment,
        "approval": ExperimentApproval,
        "run-request": RunRequest,
        "tool-config": ToolConfig,
    }
    return {
        GO_SCHEMA_DIR / f"{name}.json": json.dumps(_schema(model), indent=1, sort_keys=True) + "\n"
        for name, model in models.items()
    }
