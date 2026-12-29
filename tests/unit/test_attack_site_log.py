"""The decoy site's log is kept for ARTEX, because the site is deleted with the decoy range."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tremor import cli
from tremor.attack_run import SITE_LOG_NAME, save_site_log
from tremor.cli import EXIT_OK, _run_attack_step

LINE = '{"method": "GET", "source": "10.42.0.9", "status": 404, "uri": "/admin"}'


def test_the_sites_request_lines_are_appended_to_the_file(tmp_path: Path) -> None:
    asked: list[tuple[str, str]] = []

    def send(method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        asked.append((method, path))
        return 200, f"starting up\n{LINE}\n"

    path = tmp_path / "out" / SITE_LOG_NAME
    assert save_site_log(send, "range", path) == 1
    assert save_site_log(send, "range", path) == 1
    assert path.read_text(encoding="utf-8") == f"{LINE}\n{LINE}\n"
    assert asked[0] == ("GET", "/api/v1/namespaces/range/pods/decoy-web/log")


def test_a_site_log_that_cannot_be_read_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(OSError, match="403"):
        save_site_log(lambda _m, _p, _b: (403, "Forbidden"), "range", tmp_path / SITE_LOG_NAME)
    assert not (tmp_path / SITE_LOG_NAME).exists()


def test_a_web_step_saves_the_site_log_before_the_range_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kubernetes import client as k8s
    from kubernetes.client.exceptions import ApiException

    from tremor.ledger import RESOLVED
    from tremor.schema import AttackStepFault

    order: list[str] = []

    class Core:
        def __init__(self, _client: object) -> None:
            pass

        def read_namespace(self, _name: str) -> None:
            raise ApiException(status=404)

    def undo(_action: object) -> tuple[str, str]:
        order.append("range removed")
        return next(iter(RESOLVED)), "removed"

    def runner_send(method: str, path: str, body: object) -> tuple[int, str]:
        order.append("site log read")
        return 200, LINE

    fault = SimpleNamespace(record=lambda _a: None, close=lambda: None, location="tremor-system")
    host = SimpleNamespace(configuration=SimpleNamespace(host="h", ssl_ca_cert=None))
    host.rest_client = None
    config = SimpleNamespace(approvals=SimpleNamespace(allows=lambda _who: True))
    monkeypatch.setattr(cli, "require_approval", lambda _f, _d: SimpleNamespace(approved_by="s"))
    monkeypatch.setattr(cli, "_tool_config_or_none", lambda: config)
    monkeypatch.setattr(
        cli, "_ledger_preflight", lambda *_a: SimpleNamespace(open=lambda **_k: fault)
    )
    monkeypatch.setattr(k8s, "CoreV1Api", Core)
    monkeypatch.setattr("tremor.kube.api_client", lambda _c: host)
    monkeypatch.setattr("tremor.decoy_setup.apply_setup", lambda _p, _c: None)
    monkeypatch.setattr("tremor.decoy_setup.mint_decoy_token", lambda _c, _n: "t")
    monkeypatch.setattr("tremor.decoy_setup.delete_decoy_range_undoer", lambda _a, _c: undo)
    monkeypatch.setattr("tremor.attack_executor.live_runner_send", lambda _c: runner_send)
    monkeypatch.setattr("tremor.attack_executor.live_exec", lambda _c: None)
    monkeypatch.setattr("tremor.attack_probe_pod.pod_probes", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "tremor.attack_run.run_attack_experiment", lambda *_a, **_k: tmp_path / "attack-x.json"
    )
    monkeypatch.setenv("TREMOR_ATTACK_CONTROL_NAMESPACE", "control")
    monkeypatch.setenv("TREMOR_PROBE_IMAGE", "probe:latest")
    monkeypatch.setenv("TREMOR_DECOY_WEB_IMAGE", "web:latest")
    monkeypatch.setenv("TREMOR_ATTACK_PROBES", "listener=10.0.0.5:8080")

    exp = SimpleNamespace(
        fault=AttackStepFault(type="attack-step", step="web-path-guessing"),
        blast_radius=SimpleNamespace(namespace="range"),
    )
    args = Namespace(
        file=str(tmp_path / "x.yaml"),
        report_dir=str(tmp_path),
        approved=True,
        approvals_dir=str(tmp_path),
        context=None,
        ledger_namespace="tremor-system",
    )
    assert _run_attack_step(exp, args) == EXIT_OK  # type: ignore[arg-type]
    assert order == ["site log read", "range removed"]
    assert (tmp_path / SITE_LOG_NAME).read_text(encoding="utf-8") == f"{LINE}\n"
