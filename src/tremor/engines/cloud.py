"""Cloud VM adapters for the node-stop fault.

An adapter maps a Kubernetes node's ``spec.providerID`` to a VM, and can
describe, stop and start it. Only AWS EC2 is built. Credentials come from the
standard AWS sources on the machine running Tremor (environment, profile or
instance role), never from the experiment file.

Verification status: the adapter is tested against a fake EC2 client only. It has
not been run against a live AWS account; tests/live/test_aws_vm.py does that, opt-in.
"""

from __future__ import annotations

import importlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from tremor.engines.base import EngineError

_AWS_PROVIDER_ID = re.compile(r"^aws:///(?P<zone>[a-z0-9-]+)/(?P<id>i-[0-9a-f]{8,17})$")
_AWS_REGION = re.compile(r"^(?P<region>[a-z]{2}(?:-gov)?-[a-z]+-\d+)")

#: Tags that mean something else will replace a stopped instance.
REPLACING_TAGS = frozenset(
    {
        "aws:autoscaling:groupName",
        "eks:nodegroup-name",
        "karpenter.sh/nodepool",
        "karpenter.sh/provisioner-name",
    }
)


@dataclass(frozen=True)
class VmRef:
    provider: str
    instance_id: str
    region: str


@dataclass(frozen=True)
class VmState:
    state: str
    #: True if an Auto Scaling group, EKS node group or Karpenter owns the instance.
    auto_scaled: bool


class VmAdapter(Protocol):
    provider: str

    def parse_provider_id(self, provider_id: str) -> VmRef:
        """Raise ValueError for a providerID this adapter does not handle."""
        ...

    def describe(self, ref: VmRef) -> VmState: ...

    def stop(self, ref: VmRef) -> None: ...

    def start(self, ref: VmRef) -> None: ...

    def manual_start(self, ref: VmRef) -> str:
        """The command a person runs to start the VM if Tremor could not."""
        ...


def parse_aws_provider_id(provider_id: str) -> VmRef:
    match = _AWS_PROVIDER_ID.fullmatch(provider_id or "")
    if match is None:
        raise ValueError(f"providerID {provider_id!r} is not an AWS EC2 instance")
    region = _AWS_REGION.match(match["zone"])
    if region is None:
        raise ValueError(f"cannot work out the AWS region from zone {match['zone']!r}")
    return VmRef(provider="aws", instance_id=match["id"], region=region["region"])


class AwsEc2Adapter:
    """EC2 ``StopInstances``, ``StartInstances`` and ``DescribeInstances`` through boto3."""

    provider = "aws"

    def __init__(self, client_factory: Callable[[str], Any] | None = None) -> None:
        self._factory = client_factory or _boto3_client
        self._clients: dict[str, Any] = {}

    def _client(self, region: str) -> Any:
        if region not in self._clients:
            self._clients[region] = self._factory(region)
        return self._clients[region]

    def parse_provider_id(self, provider_id: str) -> VmRef:
        return parse_aws_provider_id(provider_id)

    def describe(self, ref: VmRef) -> VmState:
        resp = self._client(ref.region).describe_instances(InstanceIds=[ref.instance_id])
        for reservation in resp.get("Reservations", []):
            for instance in reservation.get("Instances", []):
                if instance.get("InstanceId") == ref.instance_id:
                    tags = {t.get("Key") for t in instance.get("Tags", [])}
                    return VmState(
                        state=str(instance.get("State", {}).get("Name", "unknown")),
                        auto_scaled=bool(tags & REPLACING_TAGS),
                    )
        raise EngineError(f"instance {ref.instance_id} not found in {ref.region}")

    def stop(self, ref: VmRef) -> None:
        self._client(ref.region).stop_instances(InstanceIds=[ref.instance_id])

    def start(self, ref: VmRef) -> None:
        self._client(ref.region).start_instances(InstanceIds=[ref.instance_id])

    def manual_start(self, ref: VmRef) -> str:
        return f"aws ec2 start-instances --region {ref.region} --instance-ids {ref.instance_id}"


def _boto3_client(region: str) -> Any:
    try:
        boto3 = importlib.import_module("boto3")
    except ImportError as exc:
        raise EngineError("node-stop with provider aws needs boto3: pip install boto3") from exc
    return boto3.client("ec2", region_name=region)


def build_vm_adapter(provider: str) -> VmAdapter:
    if provider == "aws":
        return AwsEc2Adapter()
    raise EngineError(f"no VM adapter for provider {provider!r}")
