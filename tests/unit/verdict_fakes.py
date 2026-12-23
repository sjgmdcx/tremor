"""An in-memory stand-in for where live verdicts and run statuses are kept."""

from __future__ import annotations

import copy
from typing import Any

from tremor.verdict import LiveVerdict

from .runner_fakes import FakeCluster


class FakeVerdictStore:
    def __init__(self, cluster: FakeCluster | None = None) -> None:
        self.cluster = cluster or FakeCluster()
        self.live: dict[str, LiveVerdict] = {}
        self.owners: dict[str, str] = {}
        self.history: list[str] = []
        self.fail = False
        self.reads = 0

    def _check(self) -> None:
        if self.fail:
            raise RuntimeError("API server unavailable")

    def get_experiment(self, name: str) -> dict[str, Any] | None:
        self.reads += 1
        self._check()
        return copy.deepcopy(self.cluster.experiments.get(name))

    def get_approval(self, name: str) -> dict[str, Any] | None:
        self._check()
        return copy.deepcopy(self.cluster.approvals.get(name))

    def read_live(self, experiment: str) -> LiveVerdict | None:
        self._check()
        return self.live.get(experiment)

    def write_live(self, live: LiveVerdict, owner_uid: str) -> None:
        self._check()
        self.live[live.experiment] = live
        self.owners[live.experiment] = owner_uid
        if not self.history or self.history[-1] != live.verdict:
            self.history.append(live.verdict)
