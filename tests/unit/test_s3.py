"""The S3-compatible bucket store: signing, credentials, retries."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from tremor.handoff import HandoffError, RunReport
from tremor.s3 import BucketStore, Credentials, resolve_credentials, sign_headers

NOW = datetime(2013, 5, 24, tzinfo=timezone.utc)
STATIC = {"AWS_ACCESS_KEY_ID": "AKIDEXAMPLE", "AWS_SECRET_ACCESS_KEY": "s3cr3t"}
REPORT = RunReport("demo", "20261221T110000.000000Z", {"report.json": b"{}", "report.md": b"#"})


class FakeHttp:
    def __init__(self, *answers: tuple[int, bytes] | Exception) -> None:
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self, method: str, url: str, body: bytes | None, headers: Mapping[str, str], proxy: bool
    ) -> tuple[int, bytes]:
        self.calls.append(
            {"method": method, "url": url, "body": body, "headers": dict(headers), "proxy": proxy}
        )
        answer = self.answers.pop(0) if self.answers else (200, b"")
        if isinstance(answer, Exception):
            raise answer
        return answer


def _store(http: FakeHttp, env: Mapping[str, str] = STATIC, **kw: Any) -> BucketStore:
    settings = {"region": "eu-west-1", "prefix": "tremor-reports", "endpoint": None, **kw}
    return BucketStore(
        "acme-chaos", **settings, environ=env, http=http, sleep=lambda s: None, clock=lambda: NOW
    )


def test_signature_matches_the_published_aws_example() -> None:
    """The PUT Object example from "Signature Calculations for the Authorization Header"."""
    body = b"Welcome to Amazon S3."
    headers = sign_headers(
        "PUT",
        "https://examplebucket.s3.amazonaws.com/test%24file.text",
        body,
        {"Date": "Fri, 24 May 2013 00:00:00 GMT", "x-amz-storage-class": "REDUCED_REDUNDANCY"},
        Credentials("AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"),
        region="us-east-1",
        now=NOW,
    )
    assert headers["Authorization"] == (
        "AWS4-HMAC-SHA256 "
        "Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request,"
        "SignedHeaders=date;host;x-amz-content-sha256;x-amz-date;x-amz-storage-class,"
        "Signature=98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd"
    )


def test_report_goes_under_prefix_experiment_and_run() -> None:
    http = FakeHttp()
    location = _store(http).put(REPORT)
    assert location == "s3://acme-chaos/tremor-reports/demo/20261221T110000.000000Z"
    base = "https://acme-chaos.s3.eu-west-1.amazonaws.com/tremor-reports/demo"
    # report.json last, so a reader that finds it finds the whole report.
    assert [c["url"] for c in http.calls] == [
        f"{base}/20261221T110000.000000Z/report.md",
        f"{base}/20261221T110000.000000Z/report.json",
    ]
    call = http.calls[1]
    assert call["method"] == "PUT"
    assert call["headers"]["x-amz-content-sha256"] == hashlib.sha256(b"{}").hexdigest()
    assert call["headers"]["Content-Type"] == "application/json"


@pytest.mark.parametrize(
    ("kw", "url"),
    [
        ({"endpoint": "https://minio.example"}, "https://minio.example/acme-chaos/tremor-reports/"),
        ({"endpoint": "https://minio.example:9000/"}, "https://minio.example:9000/acme-chaos/"),
        ({"region": "cn-north-1"}, "https://acme-chaos.s3.cn-north-1.amazonaws.com.cn/"),
        ({"prefix": ""}, "https://acme-chaos.s3.eu-west-1.amazonaws.com/demo/"),
    ],
)
def test_where_the_bucket_is(kw: dict[str, Any], url: str) -> None:
    http = FakeHttp()
    _store(http, **kw).put(REPORT)
    assert http.calls[0]["url"].startswith(url)


def test_bucket_name_with_dots_uses_the_path_so_tls_still_matches() -> None:
    http = FakeHttp()
    BucketStore(
        "acme.chaos", region="eu-west-1", environ=STATIC, http=http, clock=lambda: NOW
    ).check()
    assert http.calls[0]["url"].startswith("https://s3.eu-west-1.amazonaws.com/acme.chaos/")


def test_check_writes_one_marker() -> None:
    http = FakeHttp()
    _store(http).check()
    (call,) = http.calls
    assert call["method"] == "PUT"
    assert call["url"].endswith("/tremor-reports/.tremor-write-check")


def test_server_errors_and_lost_connections_are_retried() -> None:
    http = FakeHttp((503, b""), ConnectionResetError("reset"), (200, b""))
    _store(http).check()
    assert len(http.calls) == 3


def test_refusal_is_not_retried_and_says_why_without_the_secret() -> None:
    http = FakeHttp((403, b"<Error><Code>AccessDenied</Code><Message>x</Message></Error>"))
    with pytest.raises(HandoffError, match="HTTP 403 AccessDenied") as err:
        _store(http).check()
    assert len(http.calls) == 1
    assert "s3cr3t" not in str(err.value)


# --- credentials ----------------------------------------------------------------------


def test_static_keys_come_from_the_environment() -> None:
    env = {**STATIC, "AWS_SESSION_TOKEN": "tok"}
    assert resolve_credentials(env, region="eu-west-1", http=FakeHttp()) == Credentials(
        "AKIDEXAMPLE", "s3cr3t", "tok"
    )
    http = FakeHttp()
    _store(http, env).check()
    assert http.calls[0]["headers"]["x-amz-security-token"] == "tok"
    assert "x-amz-security-token" in http.calls[0]["headers"]["Authorization"]


def test_web_identity_token_is_exchanged_with_sts(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("jwt\n", encoding="utf-8")
    answer = (
        b"<R><Credentials><AccessKeyId>ASIA1</AccessKeyId><SecretAccessKey>a/b+c=</SecretAccessKey>"
        b"<SessionToken>sess==</SessionToken></Credentials></R>"
    )
    http = FakeHttp((200, answer))
    env = {
        "AWS_WEB_IDENTITY_TOKEN_FILE": str(token),
        "AWS_ROLE_ARN": "arn:aws:iam::1:role/tremor",
        "AWS_REGION": "eu-central-1",
    }
    creds = resolve_credentials(env, region="eu-west-1", http=http)
    assert creds == Credentials("ASIA1", "a/b+c=", "sess==")
    (call,) = http.calls
    assert call["url"] == "https://sts.eu-central-1.amazonaws.com/"
    assert b"Action=AssumeRoleWithWebIdentity" in call["body"]
    assert b"WebIdentityToken=jwt&" in call["body"] + b"&"


def test_pod_identity_agent_is_asked_with_the_pod_token(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("pod-token", encoding="utf-8")
    body = json.dumps({"AccessKeyId": "ASIA2", "SecretAccessKey": "k", "Token": "t"}).encode()
    http = FakeHttp((200, body))
    env = {
        "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://169.254.170.23/v1/credentials",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE": str(token),
    }
    assert resolve_credentials(env, region="eu-west-1", http=http) == Credentials("ASIA2", "k", "t")
    (call,) = http.calls
    assert call["headers"]["Authorization"] == "pod-token"
    assert call["proxy"] is False


def test_pod_token_is_never_sent_in_clear_to_another_host(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("pod-token", encoding="utf-8")
    http = FakeHttp()
    env = {
        "AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://evil.example/creds",
        "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE": str(token),
    }
    with pytest.raises(HandoffError, match=r"evil\.example"):
        resolve_credentials(env, region="eu-west-1", http=http)
    assert http.calls == []


@pytest.mark.parametrize("env", [{}, {"AWS_ACCESS_KEY_ID": "only-half"}])
def test_missing_credentials_are_explained(env: dict[str, str]) -> None:
    with pytest.raises(HandoffError, match="AWS_SECRET_ACCESS_KEY"):
        resolve_credentials(env, region="eu-west-1", http=FakeHttp())


def test_sts_refusal_is_explained(tmp_path: Path) -> None:
    token = tmp_path / "token"
    token.write_text("jwt", encoding="utf-8")
    http = FakeHttp((403, b"<Error><Code>AccessDenied</Code></Error>"))
    env = {"AWS_WEB_IDENTITY_TOKEN_FILE": str(token), "AWS_ROLE_ARN": "arn:aws:iam::1:role/t"}
    with pytest.raises(HandoffError, match="AccessDenied"):
        resolve_credentials(env, region="eu-west-1", http=http)


def test_a_query_string_is_signed_as_in_the_published_aws_example() -> None:
    """The GET Bucket (List Objects) example from the same page."""
    headers = sign_headers(
        "GET",
        "https://examplebucket.s3.amazonaws.com/?max-keys=2&prefix=J",
        b"",
        {},
        Credentials("AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"),
        region="us-east-1",
        now=NOW,
    )
    assert headers["Authorization"].endswith(
        "Signature=34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"
    )
