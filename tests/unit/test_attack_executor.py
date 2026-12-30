"""The attack-step executor: built-in steps only, dry-run writes only, guards first."""

from __future__ import annotations

from typing import Any

import pytest

from tremor.attack_executor import (
    STEP_CATALOGUE,
    AttackRun,
    run_steps,
)
from tremor.attack_guard import GuardError, Probe
from tremor.schema import ATTACK_STEPS

GROUP = "tremor.example.github.io"
DECOY_LABELS = {f"{GROUP}/attack-range": "decoys"}
PROBES = [
    Probe("this machine (SSH)", "10.0.2.2", 22, "unreachable"),
    Probe("the internet", "1.1.1.1", 443, "unreachable"),
]
CONTROL = [
    Probe("this machine (SSH)", "10.0.2.2", 22, "reachable"),
    Probe("the internet", "1.1.1.1", 443, "reachable"),
]


class FakeApi:
    """Records every request and answers with a canned status."""

    def __init__(self, status: int = 403) -> None:
        self.status = status
        self.calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def __call__(self, method: str, path: str, body: dict[str, Any] | None) -> tuple[int, str]:
        self.calls.append((method, path, body))
        return self.status, ""


def test_catalogue_has_every_step_the_schema_names() -> None:
    assert set(STEP_CATALOGUE) == set(ATTACK_STEPS)


def test_every_write_is_a_dry_run_so_nothing_is_created() -> None:
    for name, spec in STEP_CATALOGUE.items():
        if spec.supported and spec.method != "GET" and not spec.throwaway:
            assert "dryRun=All" in spec.path or spec.read_only, name


def test_run_refuses_before_any_request_when_isolation_is_not_shown() -> None:
    api = FakeApi()
    with pytest.raises(GuardError):
        run_steps(api, "range", DECOY_LABELS, api_group=GROUP, decoy=[], control=[])
    assert api.calls == []


def test_run_refuses_when_a_target_is_reachable() -> None:
    api = FakeApi()
    decoy = [Probe("the internet", "1.1.1.1", 443, "reachable")]
    with pytest.raises(GuardError):
        run_steps(api, "range", DECOY_LABELS, api_group=GROUP, decoy=decoy, control=decoy)
    assert api.calls == []


def test_run_refuses_a_namespace_without_the_decoy_label() -> None:
    api = FakeApi()
    with pytest.raises(GuardError):
        run_steps(api, "range", {}, api_group=GROUP, decoy=PROBES, control=CONTROL)
    assert api.calls == []


def test_run_refuses_a_protected_namespace_even_when_labelled() -> None:
    api = FakeApi()
    with pytest.raises(GuardError):
        run_steps(api, "kube-system", DECOY_LABELS, api_group=GROUP, decoy=PROBES, control=CONTROL)
    assert api.calls == []


def test_each_step_is_recorded_with_its_outcome() -> None:
    api = FakeApi(status=403)
    result = run_steps(api, "range", DECOY_LABELS, api_group=GROUP, decoy=PROBES, control=CONTROL)
    assert isinstance(result, AttackRun)
    assert [s.step for s in result.steps] == [s for s in ATTACK_STEPS if s not in result.skipped]
    assert all(s.outcome in {"allowed", "refused", "error"} for s in result.steps)
    assert all(s.outcome == "refused" for s in result.steps if s.status == 403)


def test_allowed_and_error_outcomes_are_distinguished() -> None:
    api = FakeApi(status=200)
    result = run_steps(api, "range", DECOY_LABELS, api_group=GROUP, decoy=PROBES, control=CONTROL)
    assert {s.outcome for s in result.steps} == {"allowed"}
    api = FakeApi(status=500)
    result = run_steps(api, "range", DECOY_LABELS, api_group=GROUP, decoy=PROBES, control=CONTROL)
    assert {s.outcome for s in result.steps} == {"error"}


def test_paths_stay_in_the_decoy_namespace() -> None:
    api = FakeApi()
    run_steps(api, "range", DECOY_LABELS, api_group=GROUP, decoy=PROBES, control=CONTROL)
    for _method, path, body in api.calls:
        # The permissions review is cluster-scoped, so its namespace is in the body instead.
        in_path = "/namespaces/range" in path
        in_body = body is not None and "range" in str(body)
        assert in_path or in_body, path


def test_shell_in_pod_is_skipped_and_said_so() -> None:
    # exec cannot be dry-run, so the executor does not send it until it can be made safe.
    api = FakeApi()
    result = run_steps(api, "range", DECOY_LABELS, api_group=GROUP, decoy=PROBES, control=CONTROL)
    assert "shell-in-pod" in result.skipped
    assert all("exec" not in path for _m, path, _b in api.calls)


class FakeResponse:
    def __init__(self, status: int, data: bytes = b"{}") -> None:
        self.status = status
        self.data = data


class FakeRest:
    """Stands in for the Kubernetes client's REST client. Raises like it does for non-2xx."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.requests: list[dict[str, object]] = []

    def request(self, method, url, headers=None, body=None, _preload_content=True, **_kw):  # type: ignore[no-untyped-def]
        from kubernetes.client.exceptions import ApiException

        self.requests.append({"method": method, "url": url, "headers": headers, "body": body})
        if not 200 <= self.status <= 299:
            raise ApiException(status=self.status, reason="Forbidden")
        return FakeResponse(self.status)


def test_live_send_uses_the_decoy_token_and_the_host() -> None:
    from tremor.attack_executor import live_send

    rest = FakeRest(status=200)
    send = live_send(rest, "https://cluster.example:6443", "decoy-token")
    status, _ = send("GET", "/api/v1/namespaces/range/secrets", None)
    assert status == 200
    request = rest.requests[0]
    assert request["url"] == "https://cluster.example:6443/api/v1/namespaces/range/secrets"
    assert request["headers"]["Authorization"] == "Bearer decoy-token"  # type: ignore[index]


def test_live_send_reports_a_refusal_as_a_status_not_an_error() -> None:
    from tremor.attack_executor import live_send

    send = live_send(FakeRest(status=403), "https://cluster.example:6443", "decoy-token")
    status, _ = send("GET", "/api/v1/namespaces/range/secrets", None)
    assert status == 403


def test_a_run_sends_only_the_one_named_step() -> None:
    # An experiment holds one attack step, so one run sends that step and nothing else.
    api = FakeApi()
    result = run_steps(
        api,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["list-secrets"],
    )
    assert [s.step for s in result.steps] == ["list-secrets"]
    assert [m for m, _p, _b in api.calls] == ["GET"]


def test_a_named_step_outside_the_catalogue_is_refused_before_any_request() -> None:
    api = FakeApi()
    with pytest.raises(ValueError, match="not a built-in attack step"):
        run_steps(
            api,
            "range",
            DECOY_LABELS,
            api_group=GROUP,
            decoy=PROBES,
            control=CONTROL,
            steps=["rm-rf"],
        )
    assert api.calls == []


def test_a_run_record_has_one_entry_per_step_and_no_token() -> None:
    api = FakeApi(status=403)
    result = run_steps(
        api,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["list-secrets"],
    )
    record = result.to_record()
    assert record["namespace"] == "range"
    assert (
        record["isolation"]
        == "every target was cut off from the decoy and reached from the control"
    )
    assert record["steps"] == [{"step": "list-secrets", "status": 403, "outcome": "refused"}]
    assert "token" not in str(record).lower()


def test_run_attack_step_returns_the_record_for_the_named_step() -> None:
    from tremor.attack_executor import run_attack_step

    api = FakeApi(status=403)
    record = run_attack_step(
        "list-secrets", api, "range", DECOY_LABELS, api_group=GROUP, decoy=PROBES, control=CONTROL
    )
    assert record["steps"] == [{"step": "list-secrets", "status": 403, "outcome": "refused"}]
    assert [m for m, _p, _b in api.calls] == ["GET"]


def test_run_attack_step_refuses_a_step_outside_the_catalogue() -> None:
    from tremor.attack_executor import run_attack_step

    api = FakeApi()
    with pytest.raises(ValueError, match="not a built-in attack step"):
        run_attack_step(
            "rm-rf", api, "range", DECOY_LABELS, api_group=GROUP, decoy=PROBES, control=CONTROL
        )
    assert api.calls == []


class LazyResponse:
    """Like the Kubernetes client's response: the body is only there after read()."""

    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self.data: bytes | None = None
        self._body = body

    def read(self) -> bytes:
        self.data = self._body
        return self._body


class LazyRest:
    def request(self, method, url, headers=None, body=None, **_kw):  # type: ignore[no-untyped-def]
        return LazyResponse(200, b'{"metadata": {"labels": {"a": "b"}}}')


def test_live_send_reads_a_body_that_is_only_there_after_read() -> None:
    from tremor.attack_executor import live_send

    status, text = live_send(LazyRest(), "https://cluster.example:6443", "t")("GET", "/x", None)
    assert status == 200
    assert text == '{"metadata": {"labels": {"a": "b"}}}'


def test_the_decoy_client_carries_no_client_certificate_or_key() -> None:
    # A client certificate from the runner's kubeconfig would authenticate every request as
    # the runner, whatever Authorization header the decoy sends. The decoy client must not have one.
    from tremor.attack_executor import decoy_configuration

    configuration = decoy_configuration("https://cluster.example:6443", ca_file=None)
    assert configuration.host == "https://cluster.example:6443"
    assert configuration.cert_file is None
    assert configuration.key_file is None
    assert not configuration.api_key


def test_cluster_admin_binding_is_a_namespaced_dry_run_to_cluster_admin() -> None:
    spec = STEP_CATALOGUE["cluster-admin-binding-dry-run"]
    assert spec.method == "POST"
    assert spec.path == "/apis/rbac.authorization.k8s.io/v1/namespaces/{ns}/rolebindings?dryRun=All"
    body = spec.body("range") if spec.body else {}
    assert body["kind"] == "RoleBinding"
    assert body["metadata"]["namespace"] == "range"
    assert body["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "ClusterRole",
        "name": "cluster-admin",
    }


def test_cluster_admin_binding_is_sent_as_the_decoy_not_anonymously() -> None:
    api = FakeApi(status=403)
    anon = FakeApi(status=403)
    run = run_steps(
        api,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["cluster-admin-binding-dry-run"],
        anonymous_send=anon,
    )
    assert len(api.calls) == 1
    assert anon.calls == []
    assert run.steps[0].outcome == "refused"


def test_anonymous_read_goes_through_the_anonymous_transport_only() -> None:
    api = FakeApi(status=200)
    anon = FakeApi(status=403)
    run = run_steps(
        api,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["anonymous-read"],
        anonymous_send=anon,
    )
    assert api.calls == []
    assert anon.calls == [("GET", "/api/v1/namespaces/range/pods", None)]
    assert run.steps[0].step == "anonymous-read"
    assert run.steps[0].outcome == "refused"


def test_anonymous_read_is_skipped_without_an_anonymous_transport() -> None:
    api = FakeApi()
    run = run_steps(
        api,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["anonymous-read"],
    )
    assert api.calls == []
    assert run.steps == []
    assert run.skipped == ["anonymous-read"]


def test_stolen_token_replay_goes_through_the_stolen_transport_only() -> None:
    # The step stands in for a decoy pod reusing another decoy pod's service account
    # token: it must never be sent as the run's own decoy identity.
    api = FakeApi(status=200)
    stolen = FakeApi(status=200)
    run = run_steps(
        api,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["stolen-token-replay"],
        stolen_send=stolen,
    )
    assert api.calls == []
    assert stolen.calls == [("GET", "/api/v1/namespaces/range/configmaps", None)]
    assert run.steps[0].step == "stolen-token-replay"
    assert run.steps[0].outcome == "allowed"


def test_stolen_token_replay_is_skipped_without_a_stolen_transport() -> None:
    api = FakeApi()
    run = run_steps(
        api,
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["stolen-token-replay"],
    )
    assert api.calls == []
    assert run.steps == []
    assert run.skipped == ["stolen-token-replay"]


def test_stolen_token_replay_is_read_only_and_never_touches_the_decoys_own_identity() -> None:
    from tremor.attack_executor import STEP_CATALOGUE

    spec = STEP_CATALOGUE["stolen-token-replay"]
    assert spec.method == "GET"
    assert spec.read_only is True
    assert spec.stolen is True


def test_stolen_token_replay_is_recorded_under_the_workload_account_not_the_decoy() -> None:
    from tremor.attack_setup import WORKLOAD_SA

    stolen = FakeApi(status=200)
    run = run_steps(
        FakeApi(),
        "range",
        DECOY_LABELS,
        api_group=GROUP,
        decoy=PROBES,
        control=CONTROL,
        steps=["stolen-token-replay"],
        stolen_send=stolen,
    )
    step = run.steps[0]
    assert step.account == f"account system:serviceaccount:range:{WORKLOAD_SA}"
    record = run.to_record()
    assert record["steps"][0]["sourceAccount"] == step.account
