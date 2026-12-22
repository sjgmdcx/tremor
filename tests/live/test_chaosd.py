"""Host stress through a real chaosd on a node you own. Opt-in; see docs/live-tests.md.

CI runs the same check on a kind worker (``tests/integration/test_kind_runtime.py``).
This one is for a real machine or a cloud node image.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.live import clusters
from tests.live.gate import LiveConfigError, settings, skip_reason
from tremor.toolconfig import load_tool_config

SKIP = skip_reason(os.environ, "chaosd")
pytestmark = [pytest.mark.live_chaosd, pytest.mark.skipif(SKIP is not None, reason=SKIP or "")]


@pytest.fixture(scope="module")
def values() -> dict[str, str]:
    return settings(os.environ, "chaosd")


@pytest.fixture(scope="module")
def chaosd(values: dict[str, str]) -> dict[str, Any]:
    """The chaosd section of the tool config the operator already uses."""
    path = Path(values["TREMOR_LIVE_CHAOSD_CONFIG"]).expanduser()
    if not path.is_file():
        raise LiveConfigError(f"TREMOR_LIVE_CHAOSD_CONFIG: no file at {path}")
    config = load_tool_config(path)
    if config.chaosd is None:
        raise LiveConfigError(f"{path} has no chaosd section")
    section: dict[str, Any] = config.chaosd.model_dump(by_alias=True, exclude_none=True)
    return section


@pytest.fixture(scope="module")
def cluster(values: dict[str, str], chaosd: dict[str, Any]) -> Iterator[clusters.LiveCluster]:
    with clusters.open_cluster(
        values["TREMOR_LIVE_CHAOSD_CONTEXT"], node=values["TREMOR_LIVE_CHAOSD_NODE"]
    ) as opened:
        yield opened


@pytest.mark.parametrize("stressor", sorted(clusters.STRESS))
def test_host_stress_loads_the_node_and_restore_ends_it(
    cluster: clusters.LiveCluster, chaosd: dict[str, Any], stressor: str, tmp_path: Path
) -> None:
    clusters.check_host_stress(cluster, tmp_path, stressor, chaosd)
