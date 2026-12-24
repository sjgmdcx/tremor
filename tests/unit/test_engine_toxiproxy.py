"""TCP faults through Toxiproxy, against fake pods and a fake API server."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
import yaml
from tremor.engines.toxiproxy import PodApi, ToxiproxyEngine, check_supported, toxics_undoer

from tremor.engines.base import EngineError, UndoAction
from tremor.schema import Experiment, parse_experiment

from .fakes import FakeClock
from .toxiproxy_fakes import HOME, NS, ApiError, FakeJobs, FakeToxiproxies, ProxyCore, proxy_pod

PROXY = {"service": "toxiproxy", "name": "redis"}
LATENCY = {
    "type": "tcp-latency",
    "latency": "1s",
    "jitter": "50ms",
    "percent": 25,
    "direction": "upstream",
    "proxy": PROXY,
}
IMAGE = "ghcr.io/example/tremor-runner@sha256:abc"


def _exp(valid_yaml: str, fault: dict[str, Any] | None = None) -> Experiment:
    data = yaml.safe_load(valid_yaml)
    data["fault"] = fault or LATENCY
    data["blastRadius"] = {"namespace": NS, "labelSelector": "app=demo"}
    data["restore"] = {"timeoutSeconds": 20}
    return parse_experiment(yaml.safe_dump(data))


class Rig:
    def __init__(self, *proxies: Any, image: str | None = IMAGE, version: str = "2.13.0") -> None:
        pods = list(proxies) or [proxy_pod()]
        self.core = ProxyCore(pods)
        self.toxi = FakeToxiproxies(*[p.metadata.name for p in pods], version=version)
        self.jobs = FakeJobs()
        self.clock = FakeClock()
        self.recorded: list[UndoAction] = []
        self.engine = ToxiproxyEngine(
            self.core,
            self.jobs,
            self.toxi,
            namespace=HOME,
            image=image,
            service_account="tremor-job",
            sleep=self.clock.sleep,
            clock=self.clock,
        )
        self.engine.set_undo_recorder(self._record, "run1")

    def _record(self, action: UndoAction) -> None:
        assert self.jobs.jobs == {}, "recorded after the first change"
        assert self.toxi.writes == [], "recorded after the first change"
        self.recorded.append(action)

    def toxic(self, pod: str = "toxiproxy-a") -> dict[str, Any]:
        (toxic,) = self.toxi.toxics[pod]
        return toxic


@pytest.fixture
def exp(valid_yaml: str) -> Experiment:
    return _exp(valid_yaml)


# --- injection ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fault", "kind", "attributes"),
    [
        ({"type": "tcp-latency", "latency": "2s"}, "latency", {"latency": 2000, "jitter": 0}),
        ({"type": "tcp-bandwidth", "rate": "80kbit"}, "bandwidth", {"rate": 10}),
        ({"type": "tcp-timeout"}, "timeout", {"timeout": 0}),
        ({"type": "tcp-timeout", "after": "5s"}, "timeout", {"timeout": 5000}),
        ({"type": "tcp-reset"}, "reset_peer", {"timeout": 0}),
        ({"type": "tcp-reset", "after": "500ms"}, "reset_peer", {"timeout": 500}),
    ],
)
def test_each_fault_is_one_toxic(
    valid_yaml: str, fault: dict[str, Any], kind: str, attributes: dict[str, int]
) -> None:
    rig = Rig()
    rig.engine.inject(_exp(valid_yaml, {**fault, "percent": 100, "proxy": PROXY}))
    toxic = rig.toxic()
    assert (toxic["type"], toxic["attributes"]) == (kind, attributes)
    assert (toxic["stream"], toxic["toxicity"]) == ("downstream", 1.0)


def test_a_toxic_goes_to_every_pod_behind_the_service(exp: Experiment) -> None:
    rig = Rig(proxy_pod("toxiproxy-a"), proxy_pod("toxiproxy-b", "fd00::2"))
    injection = rig.engine.inject(exp)
    first, second = rig.toxic("toxiproxy-a"), rig.toxic("toxiproxy-b")
    assert first == second
    assert first["name"].startswith("tremor-")
    assert first["stream"] == "upstream"
    assert first["toxicity"] == 0.25
    assert first["attributes"] == {"latency": 1000, "jitter": 50}
    assert injection.engine == "toxiproxy"
    assert injection.targets == ["toxiproxy/redis"]
    assert injection.details["toxic"] == first["name"]
    assert injection.details["upstreams"] == ["redis:6379"]
    assert injection.details["pods"] == ["toxiproxy-a", "toxiproxy-b"]
    # Nothing but its own toxic: a reset would clear everyone's.
    assert {path for _, _, path in rig.toxi.writes} == {"/proxies/redis/toxics"}


def test_every_run_has_a_name_of_its_own(exp: Experiment) -> None:
    names = {Rig().engine.inject(exp).details["toxic"] for _ in range(5)}
    assert len(names) == 5


def test_a_dry_run_checks_everything_and_changes_nothing(exp: Experiment) -> None:
    rig = Rig()
    injection = rig.engine.inject(exp, dry_run=True)
    assert injection.dry_run
    assert injection.details["upstreams"] == ["redis:6379"]
    assert (rig.toxi.writes, rig.jobs.jobs, rig.recorded) == ([], {}, [])


def test_another_api_port_is_used(valid_yaml: str) -> None:
    rig = Rig()
    rig.toxi.port = 9000
    rig.engine.inject(_exp(valid_yaml, {**LATENCY, "proxy": {**PROXY, "apiPort": 9000}}))
    assert rig.toxic()


def _refused(rig: Rig, exp: Experiment, match: str) -> None:
    for dry_run in (True, False):
        with pytest.raises(EngineError, match=match):
            rig.engine.inject(exp, dry_run=dry_run)
    assert (rig.toxi.writes, rig.jobs.jobs, rig.recorded) == ([], {}, [])


def test_what_is_refused_before_anything_changes(valid_yaml: str, exp: Experiment) -> None:
    other = _exp(valid_yaml, {**LATENCY, "proxy": {**PROXY, "service": "nope"}})
    _refused(Rig(), other, "no Service 'nope'")
    unknown = _exp(valid_yaml, {**LATENCY, "proxy": {**PROXY, "name": "mysql"}})
    _refused(Rig(), unknown, "no proxy 'mysql'")
    _refused(Rig(proxy_pod(phase="Pending")), exp, "no running pods behind")
    _refused(Rig(proxy_pod(ip=None)), exp, "no address")
    many = [proxy_pod(f"toxiproxy-{n}") for n in range(11)]
    _refused(Rig(*many), exp, "11 pods")
    _refused(Rig(image=None), exp, r"runner\.jobImage")

    rig = Rig()
    rig.toxi.enabled = False
    _refused(rig, exp, "disabled")
    rig = Rig()
    rig.core.selector = {}
    _refused(rig, exp, "no selector")


def test_a_proxy_with_a_toxic_already_is_refused(exp: Experiment) -> None:
    """The two would mix, and the result would be the work of both."""
    rig = Rig(proxy_pod("toxiproxy-a"), proxy_pod("toxiproxy-b"))
    rig.toxi.toxics["toxiproxy-b"].append({"name": "team_latency"})
    _refused(rig, exp, "already has toxic team_latency in pod toxiproxy-b")


@pytest.mark.parametrize("version", ["2.12.0", "2.1.4", "1.9.9"])
def test_a_version_that_can_hang_on_removal_is_refused(exp: Experiment, version: str) -> None:
    _refused(Rig(version=version), exp, r"2\.13")


@pytest.mark.parametrize("version", ["2.13.0", "v2.13.1", "3.0.0", "git"])
def test_newer_versions_and_builds_of_ones_own_are_not(exp: Experiment, version: str) -> None:
    rig = Rig(version=version)
    assert rig.engine.inject(exp).details["versions"] == [version]


@pytest.mark.parametrize(
    ("status", "match"),
    [
        (401, "TOXIPROXY_AUTH_TOKEN"),
        (403, "pods/proxy"),
        (503, "listen on every address"),
        (500, "500"),
    ],
)
def test_an_api_that_does_not_answer_is_explained(exp: Experiment, status: int, match: str) -> None:
    rig = Rig()
    rig.toxi.broken["toxiproxy-a"] = status
    _refused(rig, exp, match)


def test_only_tcp_faults(valid_yaml: str) -> None:
    http = {"type": "http-delay", "delay": "1s", "percent": 5, "service": "web"}
    with pytest.raises(EngineError, match="only TCP faults"):
        Rig().engine.inject(_exp(valid_yaml, http))


def test_a_rate_toxiproxy_cannot_express_is_refused_without_a_cluster(valid_yaml: str) -> None:
    fault = {"type": "tcp-bandwidth", "percent": 100, "proxy": PROXY}
    check_supported(_exp(valid_yaml, {**fault, "rate": "1mbit"}))
    with pytest.raises(EngineError, match="multiple of 8kbit"):
        check_supported(_exp(valid_yaml, {**fault, "rate": "100kbit"}))


# --- the timer ------------------------------------------------------------------------


def test_the_timer_runs_before_the_first_toxic_and_outlasts_the_window(exp: Experiment) -> None:
    rig = Rig(proxy_pod("toxiproxy-a"), proxy_pod("toxiproxy-b", "fd00::2"))
    call = rig.toxi.call

    def checked(method: str, *args: Any, **kw: Any) -> Any:
        assert method == "GET" or rig.jobs.reads >= 2, "injected before the timer was ready"
        return call(method, *args, **kw)

    rig.toxi.call = checked  # type: ignore[method-assign]
    started = datetime.now(timezone.utc)
    injection = rig.engine.inject(exp)
    ((namespace, _), job), *rest = rig.jobs.jobs.items()
    assert (namespace, rest) == (HOME, [])
    pod = job["spec"]["template"]["spec"]
    (container,), (check,) = pod["containers"], pod["initContainers"]
    args = container["args"]
    assert args[0] == "toxic-timer"
    assert args[args.index("--toxic") + 1] == injection.details["toxic"]
    assert args[args.index("--proxy") + 1] == "redis"
    assert [args[i + 1] for i, a in enumerate(args) if a == "--api"] == [
        "http://10.0.0.1:8474",
        "http://[fd00::2]:8474",
    ]
    until = datetime.fromisoformat(args[args.index("--until") + 1])
    left = (until - started).total_seconds()
    assert exp.duration_seconds + 120 < left < exp.duration_seconds + 200
    assert job["spec"]["activeDeadlineSeconds"] > left
    assert check["args"] == [*args, "--check"]
    assert {container["image"], check["image"]} == {IMAGE}


def test_no_toxic_without_a_timer(exp: Experiment) -> None:
    rig = Rig()
    rig.jobs.stuck = True
    with pytest.raises(EngineError, match=f"kubectl -n {HOME} describe job"):
        rig.engine.inject(exp)
    assert rig.toxi.toxics["toxiproxy-a"] == []
    # The runner restores after a failed injection, which takes the Job away again.
    assert rig.engine.restore(exp, None).ok
    assert rig.jobs.jobs == {}

    rig = Rig()
    rig.jobs.create_error = ApiError(403, "forbidden")
    with pytest.raises(EngineError, match="forbidden"):
        rig.engine.inject(exp)
    assert rig.toxi.toxics["toxiproxy-a"] == []


@pytest.mark.parametrize("minutes", [-5, 5])
def test_a_clock_that_is_wrong_is_refused(exp: Experiment, minutes: int) -> None:
    """The timer would fire during the fault, or long after it."""
    rig = Rig()
    rig.jobs.skew = timedelta(minutes=minutes)
    with pytest.raises(EngineError, match="clock"):
        rig.engine.inject(exp)
    assert rig.toxi.toxics["toxiproxy-a"] == []


def test_a_stop_while_waiting_for_the_timer_is_heeded(exp: Experiment) -> None:
    class Stop(Exception):
        pass

    rig = Rig()
    rig.jobs.stuck = True

    def stop() -> None:
        if rig.jobs.reads:
            raise Stop

    rig.engine.set_stop_check(stop)
    with pytest.raises(Stop):
        rig.engine.inject(exp)
    assert rig.toxi.toxics["toxiproxy-a"] == []


# --- taking the fault away ------------------------------------------------------------


def test_halt_and_restore_take_away_the_toxic_and_the_timer(exp: Experiment) -> None:
    rig = Rig(proxy_pod("toxiproxy-a"), proxy_pod("toxiproxy-b"))
    injection = rig.engine.inject(exp)
    rig.toxi.toxics["toxiproxy-b"].append({"name": "somebody-elses"})
    before = rig.engine.snapshot(exp)
    assert "removed toxic" in rig.engine.halt(injection)
    assert rig.toxi.toxics == {"toxiproxy-a": [], "toxiproxy-b": [{"name": "somebody-elses"}]}
    assert rig.jobs.jobs == {}
    assert "already" in rig.engine.halt(injection)
    assert rig.engine.restore(exp, before).ok
    assert all(path != "/reset" for _, _, path in rig.toxi.writes)


def test_restore_without_an_injection(exp: Experiment) -> None:
    rig = Rig()
    assert rig.engine.restore(exp, None).ok
    assert rig.toxi.writes == []


def test_an_injection_that_fails_part_way_is_undone(exp: Experiment) -> None:
    rig = Rig(proxy_pod("toxiproxy-a"), proxy_pod("toxiproxy-b"))
    call = rig.toxi.call

    def flaky(method: str, namespace: str, pod: str, *args: Any, **kw: Any) -> Any:
        if method == "POST" and pod == "toxiproxy-b":
            raise TimeoutError("timed out")
        return call(method, namespace, pod, *args, **kw)

    rig.toxi.call = flaky  # type: ignore[method-assign]
    with pytest.raises(EngineError, match="timed out"):
        rig.engine.inject(exp)
    assert rig.engine.restore(exp, None).ok
    assert rig.toxi.toxics == {"toxiproxy-a": [], "toxiproxy-b": []}


def test_the_timer_stays_while_a_toxic_cannot_be_removed(exp: Experiment) -> None:
    """It is what will clear the toxic if Tremor never can."""
    rig = Rig(proxy_pod("toxiproxy-a"), proxy_pod("toxiproxy-b"))
    injection = rig.engine.inject(exp)
    rig.toxi.broken["toxiproxy-a"] = 503
    result = rig.engine.restore(exp, None)
    assert not result.ok
    assert result.waited_seconds >= 20
    assert result.manual_actions == [rig.recorded[0].manual]
    assert len(rig.jobs.jobs) == 1
    # The other pod is not left waiting for the broken one.
    assert rig.toxi.toxics["toxiproxy-b"] == []
    rig.toxi.broken.clear()
    assert "removed" in rig.engine.halt(injection)
    assert rig.jobs.jobs == {}


def test_a_pod_that_is_gone_took_its_toxic_with_it(exp: Experiment) -> None:
    rig = Rig()
    injection = rig.engine.inject(exp)
    del rig.toxi.toxics["toxiproxy-a"]
    assert "already" in rig.engine.halt(injection)


def test_a_timer_that_cannot_be_deleted_is_no_failure(exp: Experiment) -> None:
    rig = Rig()
    injection = rig.engine.inject(exp)
    rig.jobs.delete_error = ApiError(403)
    note = rig.engine.halt(injection)
    assert "removed toxic" in note
    assert "ends by itself" in note
    assert rig.engine.restore(exp, None).ok


def test_recover_undoes_it_from_the_ledger_alone(exp: Experiment) -> None:
    rig = Rig(proxy_pod("toxiproxy-a"), proxy_pod("toxiproxy-b"))
    injection = rig.engine.inject(exp)
    (action,) = rig.recorded
    action = UndoAction.model_validate_json(action.model_dump_json())
    toxic = injection.details["toxic"]
    assert action.kind == "clear-toxics"
    path = f"/api/v1/namespaces/{NS}/pods/toxiproxy-a:8474/proxy/proxies/redis/toxics/{toxic}"
    assert f'kubectl delete --raw "{path}"' in action.manual

    undo = toxics_undoer(rig.jobs, rig.toxi)
    rig.toxi.broken["toxiproxy-b"] = 503
    with pytest.raises(EngineError, match="toxiproxy-b"):
        undo(action)
    assert len(rig.jobs.jobs) == 1
    rig.toxi.broken.clear()
    assert undo(action)[0] == "undone"
    assert rig.jobs.jobs == {}
    assert undo(action)[0] == "already-undone"


# --- a fault that did not last --------------------------------------------------------


def test_a_fault_that_lasted_raises_no_doubt(exp: Experiment) -> None:
    rig = Rig()
    assert rig.engine.fault_doubt(rig.engine.inject(exp)) is None


def test_a_toxic_that_went_early_is_noticed(exp: Experiment) -> None:
    """A Toxiproxy that restarts forgets its toxics."""
    rig = Rig()
    injection = rig.engine.inject(exp)
    rig.toxi.toxics["toxiproxy-a"].clear()
    assert "toxiproxy-a" in str(rig.engine.fault_doubt(injection))


def test_a_proxy_pod_that_joined_during_the_fault_is_noticed(exp: Experiment) -> None:
    rig = Rig()
    injection = rig.engine.inject(exp)
    rig.core.pods.append(proxy_pod("toxiproxy-new"))
    assert "toxiproxy-new" in str(rig.engine.fault_doubt(injection))


def test_a_check_that_fails_is_a_doubt_and_not_an_error(exp: Experiment) -> None:
    rig = Rig()
    injection = rig.engine.inject(exp)
    rig.toxi.broken["toxiproxy-a"] = OSError("gone")
    assert "could not check" in str(rig.engine.fault_doubt(injection))


# --- the way to the pod ---------------------------------------------------------------


def test_calls_go_through_the_api_server_with_its_credentials() -> None:
    from kubernetes import client

    seen: list[tuple[str, str, str | None, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path, self.headers.get("Authorization"), body))
            code, text = {"DELETE": (204, b""), "GET": (404, b"<html>")}.get(
                self.command, (200, b'{"name": "t"}')
            )
            self.send_response(code)
            self.send_header("Content-Length", str(len(text)))
            self.end_headers()
            self.wfile.write(text)

        do_GET = do_POST = do_DELETE = _answer

        def log_message(self, *_: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = client.Configuration()  # type: ignore[no-untyped-call]
    config.host = f"http://127.0.0.1:{server.server_port}"
    config.api_key = {"authorization": "Bearer secret"}
    config.api_key.update({"BearerToken": "Bearer secret"})
    api = PodApi(client.ApiClient(config))
    try:
        body = {"name": "t"}
        assert api.call("POST", "shop", "p", 8474, "/proxies/r/toxics", body) == (200, body)
        assert api.call("DELETE", "shop", "p", 8474, "/proxies/r/toxics/t") == (204, None)
        assert api.call("GET", "shop", "p", 8474, "/version") == (404, None)
    finally:
        server.shutdown()
        server.server_close()
    prefix = "/api/v1/namespaces/shop/pods/p:8474/proxy"
    assert [(m, p) for m, p, _, _ in seen] == [
        ("POST", f"{prefix}/proxies/r/toxics"),
        ("DELETE", f"{prefix}/proxies/r/toxics/t"),
        ("GET", f"{prefix}/version"),
    ]
    assert {auth for _, _, auth, _ in seen} == {"Bearer secret"}
    assert json.loads(seen[0][3]) == body
