"""Field sensitivity annotations for the run record's JSON Schema.

Each field of ``report.json`` carries an ``x-tremor-sensitivity`` level so that a
console, sink or agent integration can decide what to show or send without guessing
from key names. A level on a nested field overrides the level of the field that
contains it, so ``experiment`` is public but ``experiment.steadyState.probes[].url``
is internal.

- ``public``: safe to show and to send to sinks, trackers and agents.
- ``conditional``: show it, but send it outside Tremor only if the workspace allows.
- ``internal``: show only to signed-in users and never send outside Tremor. These
  fields hold free text, URLs or hostnames that can reveal internal systems.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

KEY = "x-tremor-sensitivity"
PUBLIC = "public"
CONDITIONAL = "conditional"
INTERNAL = "internal"


def level(value: str, **kwargs: Any) -> Any:
    """A ``Field`` carrying the sensitivity level, plus any other ``Field`` arguments."""
    return Field(json_schema_extra={KEY: value}, **kwargs)
