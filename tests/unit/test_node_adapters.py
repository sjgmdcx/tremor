"""The AWS EC2 adapter and the chaosd HTTPS client, against fakes only."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from tremor.engines.base import EngineError
from tremor.engines.chaosd import (
    ChaosdAttackFailedError,
    ChaosdError,
    ChaosdNotFoundError,
    HttpsChaosdClient,
)
from tremor.engines.cloud import AwsEc2Adapter, VmRef, parse_aws_provider_id
from tremor.toolconfig import ChaosdConfig


@pytest.mark.parametrize(
    ("provider_id", "region"),
    [
        ("aws:///eu-west-1a/i-0123456789abcdef0", "eu-west-1"),
        ("aws:///us-west-2-lax-1a/i-0abcdef01", "us-west-2"),
        ("aws:///us-gov-west-1a/i-0123456789abcdef0", "us-gov-west-1"),
    ],
)
def test_parse_aws_provider_id(provider_id: str, region: str) -> None:
    ref = parse_aws_provider_id(provider_id)
    assert ref.region == region
    assert ref.instance_id.startswith("i-")


@pytest.mark.parametrize(
    "bad", ["", "gce://p/z/n", "aws:///eu-west-1a/not-an-id", "aws://eu-west-1a/i-01234567"]
)
def test_parse_aws_provider_id_refuses_others(bad: str) -> None:
    with pytest.raises(ValueError, match="providerID"):
        parse_aws_provider_id(bad)


@dataclass
class FakeEc2:
    state: str = "running"
    tags: list[dict[str, str]] = field(default_factory=list)
    calls: list[tuple[str, list[str]]] = field(default_factory=list)

    def describe_instances(self, InstanceIds: list[str]) -> dict[str, Any]:
        self.calls.append(("describe", InstanceIds))
        return {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": InstanceIds[0],
                            "State": {"Name": self.state},
                            "Tags": self.tags,
                        }
                    ]
                }
            ]
        }

    def stop_instances(self, InstanceIds: list[str]) -> None:
        self.calls.append(("stop", InstanceIds))

    def start_instances(self, InstanceIds: list[str]) -> None:
        self.calls.append(("start", InstanceIds))


REF = VmRef(provider="aws", instance_id="i-0123456789abcdef0", region="eu-west-1")


def test_aws_adapter_calls_ec2_in_the_instances_region() -> None:
    ec2 = FakeEc2()
    regions: list[str] = []

    def factory(region: str) -> FakeEc2:
        regions.append(region)
        return ec2

    adapter = AwsEc2Adapter(client_factory=factory)
    assert adapter.describe(REF).state == "running"
    adapter.stop(REF)
    adapter.start(REF)
    assert [c[0] for c in ec2.calls] == ["describe", "stop", "start"]
    assert regions == ["eu-west-1"]


@pytest.mark.parametrize(
    "tag", ["aws:autoscaling:groupName", "eks:nodegroup-name", "karpenter.sh/nodepool"]
)
def test_aws_adapter_spots_instances_something_else_will_replace(tag: str) -> None:
    ec2 = FakeEc2(tags=[{"Key": tag, "Value": "x"}])
    assert AwsEc2Adapter(client_factory=lambda _: ec2).describe(REF).auto_scaled


def test_aws_adapter_missing_instance_is_an_engine_error() -> None:
    class Empty(FakeEc2):
        def describe_instances(self, InstanceIds: list[str]) -> dict[str, Any]:
            return {"Reservations": []}

    with pytest.raises(EngineError, match="not found"):
        AwsEc2Adapter(client_factory=lambda _: Empty()).describe(REF)


def test_aws_manual_start_command() -> None:
    assert AwsEc2Adapter(client_factory=lambda _: FakeEc2()).manual_start(REF) == (
        "aws ec2 start-instances --region eu-west-1 --instance-ids i-0123456789abcdef0"
    )


# --- chaosd ---------------------------------------------------------------------


@dataclass
class FakeResponse:
    status: int
    body: bytes

    def read(self) -> bytes:
        return self.body


@dataclass
class FakeConnection:
    status: int = 200
    body: bytes | None = None
    requests: list[tuple[str, str, Any]] = field(default_factory=list)
    fail: bool = False

    def request(self, method: str, path: str, body: Any = None, headers: Any = None) -> None:
        if self.fail:
            raise ConnectionRefusedError("refused")
        self.requests.append((method, path, body))

    def getresponse(self) -> FakeResponse:
        if self.body is not None:
            return FakeResponse(self.status, self.body)
        uid = json.loads(self.requests[-1][2] or b"{}").get("uid", "")
        return FakeResponse(self.status, json.dumps({"status": 200, "uid": uid}).encode())

    def close(self) -> None:
        pass


CONFIG = ChaosdConfig(ca_file="/etc/tremor/ca.pem", server_name="chaosd.example")


def _client(conn: FakeConnection, seen: list[tuple[str, int]]) -> HttpsChaosdClient:
    def connector(host: str, port: int) -> Any:
        seen.append((host, port))
        return conn

    return HttpsChaosdClient(CONFIG, connector=connector)


def test_chaosd_create_posts_to_the_stress_endpoint() -> None:
    conn, seen = FakeConnection(), list[tuple[str, int]]()
    uid = _client(conn, seen).create_stress("10.0.0.11", {"uid": "u-1", "action": "cpu"})
    assert uid == "u-1"
    assert seen == [("10.0.0.11", 31768)]
    method, path, body = conn.requests[0]
    assert (method, path) == ("POST", "/api/attack/stress")
    assert json.loads(body)["action"] == "cpu"


def test_chaosd_commands_post_to_the_user_defined_endpoint() -> None:
    conn = FakeConnection()
    body = {"uid": "u-1", "attackCmd": "a", "recoverCmd": "b"}
    assert _client(conn, []).create_command("10.0.0.11", body) == "u-1"
    assert conn.requests[0][:2] == ("POST", "/api/attack/user_defined")


def test_chaosd_recovering_a_failed_attack_is_told_apart() -> None:
    # The message a running chaosd 1.7 sends.
    body = b'{"message": "error.api.internal_server_error: can not recover error experiment"}'
    with pytest.raises(ChaosdAttackFailedError):
        _client(FakeConnection(status=500, body=body), []).recover("10.0.0.11", "u-1")


def test_chaosd_create_rejects_a_different_uid() -> None:
    conn = FakeConnection(body=b'{"status": 200, "uid": "other"}')
    with pytest.raises(ChaosdError, match="uid"):
        _client(conn, []).create_stress("10.0.0.11", {"uid": "u-1"})


def test_chaosd_recover_deletes_by_uid() -> None:
    conn = FakeConnection(body=b"{}")
    _client(conn, []).recover("10.0.0.11", "u-1")
    assert conn.requests[0][:2] == ("DELETE", "/api/attack/u-1")


def test_chaosd_recover_404_is_not_found() -> None:
    conn = FakeConnection(status=404, body=b"{}")
    with pytest.raises(ChaosdNotFoundError):
        _client(conn, []).recover("10.0.0.11", "u-1")


@pytest.mark.parametrize("status", [400, 500])
def test_chaosd_errors_are_raised(status: int) -> None:
    conn = FakeConnection(status=status, body=b'{"error": true}')
    with pytest.raises(ChaosdError, match=str(status)):
        _client(conn, []).recover("10.0.0.11", "u-1")


def test_chaosd_unreachable_is_a_chaosd_error() -> None:
    with pytest.raises(ChaosdError, match="unreachable"):
        _client(FakeConnection(fail=True), []).recover("10.0.0.11", "u-1")


def test_chaosd_manual_recover_pins_the_server_name() -> None:
    text = HttpsChaosdClient(CONFIG).manual_recover("10.0.0.11", "u-1")
    assert "--cacert /etc/tremor/ca.pem" in text
    assert "--resolve chaosd.example:31768:10.0.0.11" in text
    assert text.endswith("https://chaosd.example:31768/api/attack/u-1")
