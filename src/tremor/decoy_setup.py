"""Applies the setup plan in order, and stops at the first object that fails.

The plan puts the deny-all policy first. Nothing after a failed object is applied, so a
namespace is never left with identities or a probe but no policy.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def apply_setup(plan: list[dict[str, Any]], apply: Callable[[dict[str, Any]], None]) -> int:
    """Apply each object in order. Returns how many were applied. Stops at a failure."""
    done = 0
    for obj in plan:
        apply(obj)
        done += 1
    return done
