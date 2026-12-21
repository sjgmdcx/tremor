from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

VALID_EXPERIMENT = """\
apiVersion: tremor/v1alpha1
kind: Experiment
metadata:
  name: demo-survives-pod-loss
  description: One pod of the demo app is deleted.
hypothesis: Deleting one demo pod leaves the Deployment at full readiness within 60 seconds.
steadyState:
  allowedHosts:
    - 127.0.0.1
    - prometheus.monitoring
  probes:
    - name: demo-responds
      type: http
      url: http://127.0.0.1:8080/
      expectStatus: 200
      timeoutSeconds: 2
    - name: error-rate-low
      type: prometheus
      url: http://prometheus.monitoring:9090
      query: sum(rate(http_requests_total{code=~"5.."}[1m]))
      comparator: "<"
      threshold: 0.05
fault:
  type: pod-delete
  gracePeriodSeconds: 0
blastRadius:
  namespace: tremor-demo
  labelSelector: app=demo
  maxPods: 1
abortConditions:
  - probe: demo-responds
    consecutiveFailures: 2
duration: 30s
"""


@pytest.fixture
def valid_yaml() -> str:
    return VALID_EXPERIMENT


@pytest.fixture
def experiment_file(tmp_path: Path, valid_yaml: str) -> Path:
    path = tmp_path / "experiment.yaml"
    path.write_text(valid_yaml, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _no_user_tool_config(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never read the developer's own tool config during tests."""
    monkeypatch.setenv("TREMOR_CONFIG", str(tmp_path_factory.getbasetemp() / "no-config.yaml"))


@pytest.fixture(autouse=True)
def _default_api_group(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every test starts on the default owner and API group, resolved afresh."""
    from tremor import apigroup, project

    monkeypatch.delenv("TREMOR_API_GROUP", raising=False)
    monkeypatch.delenv("TREMOR_OWNER", raising=False)
    apigroup.reset_cache()
    project.reset_cache()
    yield
    apigroup.reset_cache()
    project.reset_cache()
