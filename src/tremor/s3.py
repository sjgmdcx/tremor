"""Store run reports in an S3-compatible bucket, using only the standard library.

An AWS SDK would add tens of megabytes to the runner image for one PUT, so this
module signs the request itself (AWS Signature Version 4). It works with any store
that accepts that signature over HTTPS: Amazon S3, MinIO, Ceph, Cloudflare R2, and
Google Cloud Storage through its S3-compatible endpoint with HMAC keys. Azure Blob
Storage has no such endpoint.

Credentials are looked up for each request, in this order:

1. ``AWS_ACCESS_KEY_ID`` and ``AWS_SECRET_ACCESS_KEY`` (and ``AWS_SESSION_TOKEN``),
   which a Job gets from ``credentials.existingSecret`` in the Helm chart.
2. EKS IAM roles for service accounts: the pod's web identity token, exchanged with
   AWS STS.
3. EKS Pod Identity: the agent on the node.

The node's own instance role is never used, because every pod on the node shares it.

A run Job's identity needs ``s3:PutObject`` on the prefix and nothing else. It cannot
read, list or delete reports. The console's needs ``s3:ListBucket`` on the bucket and
``s3:GetObject`` on the prefix, and cannot write; see :class:`BucketReader`. Set how long
reports are kept with a lifecycle rule on the bucket.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import http.client
import ipaddress
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from tremor.handoff import HandoffError, RunReport

ACCESS_KEY_ENV = "AWS_ACCESS_KEY_ID"
SECRET_KEY_ENV = "AWS_SECRET_ACCESS_KEY"  # noqa: S105 (env var name, not a secret)
SESSION_TOKEN_ENV = "AWS_SESSION_TOKEN"  # noqa: S105 (env var name, not a secret)
WEB_IDENTITY_FILE_ENV = "AWS_WEB_IDENTITY_TOKEN_FILE"
ROLE_ARN_ENV = "AWS_ROLE_ARN"
CONTAINER_URI_ENV = "AWS_CONTAINER_CREDENTIALS_FULL_URI"
CONTAINER_TOKEN_FILE_ENV = "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE"  # noqa: S105

#: Signed into requests to a custom endpoint that names no region. MinIO's default.
DEFAULT_REGION = "us-east-1"
#: Written by the check before each run, to prove a report could be stored.
CHECK_OBJECT = ".tremor-write-check"
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = (1.0, 2.0)
TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 64 * 1024
#: Reading only: a listing page of 1000 keys fits well inside this.
MAX_LIST_PAGES = 200
#: The shortest AWS session is 15 minutes, so a reader can reuse credentials this long.
CREDENTIALS_REUSE_SECONDS = 300.0

_CONTENT_TYPES = {".json": "application/json", ".md": "text/markdown; charset=utf-8"}
_ERROR_CODE = re.compile(rb"<Code>([A-Za-z0-9.]{1,64})</Code>")
#: Addresses the ECS and EKS credential agents use. Loopback is allowed as well.
_AGENT_HOSTS = frozenset({"169.254.170.2", "169.254.170.23", "fd00:ec2::23"})

#: Characters S3 leaves unencoded in a key's path.
_KEY_SAFE = "/-_.~"
MAX_LIST_BYTES = 8 * 1024 * 1024
_CONTENTS = re.compile(rb"<Contents>(.*?)</Contents>", re.DOTALL)

#: method, url, body, headers, whether to use the environment's proxy -> status, body
HttpFn = Callable[[str, str, "bytes | None", Mapping[str, str], bool], "tuple[int, bytes]"]


@dataclass(frozen=True)
class Credentials:
    access_key: str
    secret_key: str = field(repr=False)
    session_token: str | None = field(default=None, repr=False)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _http(
    method: str,
    url: str,
    body: bytes | None,
    headers: Mapping[str, str],
    proxy: bool,
    *,
    limit: int = MAX_RESPONSE_BYTES,
) -> tuple[int, bytes]:
    request = urllib.request.Request(  # noqa: S310 (callers fix or check the scheme)
        url, data=body, headers=dict(headers), method=method
    )
    handlers: list[urllib.request.BaseHandler] = [_NoRedirect()]
    if not proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return int(response.status), response.read(limit)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read(MAX_RESPONSE_BYTES)


def _dns_suffix(region: str) -> str:
    return "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"


def _describe(status: int, body: bytes) -> str:
    code = _ERROR_CODE.search(body)
    return f"HTTP {status}" + (f" {code[1].decode()}" if code else "")


def _call(
    what: str,
    send: Callable[[], tuple[int, bytes]],
    sleep: Callable[[float], None],
) -> bytes:
    """Send with retries on lost connections, 429 and 5xx. Raises HandoffError."""
    problem = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            status, body = send()
        except (OSError, http.client.HTTPException) as exc:
            problem = str(getattr(exc, "reason", None) or exc) or type(exc).__name__
        else:
            if 200 <= status < 300:
                return body
            problem = _describe(status, body)
            if status != 429 and status < 500:
                break
        if attempt < MAX_ATTEMPTS:
            sleep(BACKOFF_SECONDS[attempt - 1])
    raise HandoffError(f"{what} failed: {problem}")


def _xml(body: bytes, tag: str) -> str | None:
    """The text of the first ``tag``. S3's answers are flat enough not to need a parser."""
    found = re.search(rf"<{tag}>([^<]*)</{tag}>".encode(), body)
    return html.unescape(found[1].decode("utf-8", "replace")) if found else None


# --- credentials --------------------------------------------------------------------------


def _read_token(path: str, name: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise HandoffError(f"cannot read the token file in ${name}: {exc.strerror}") from exc


def _from_web_identity(
    env: Mapping[str, str], region: str, http: HttpFn, sleep: Callable[[float], None]
) -> Credentials:
    token = _read_token(env[WEB_IDENTITY_FILE_ENV], WEB_IDENTITY_FILE_ENV)
    sts_region = env.get("AWS_REGION") or env.get("AWS_DEFAULT_REGION") or region
    url = f"https://sts.{sts_region}.{_dns_suffix(sts_region)}/"
    form = urlencode(
        {
            "Action": "AssumeRoleWithWebIdentity",
            "Version": "2011-06-15",
            "RoleArn": env[ROLE_ARN_ENV],
            "RoleSessionName": env.get("AWS_ROLE_SESSION_NAME") or "tremor",
            "WebIdentityToken": token,
        }
    ).encode("ascii")
    headers = {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "tremor"}
    body = _call(
        "signing in to AWS with the pod's web identity",
        lambda: http("POST", url, form, headers, True),
        sleep,
    )
    values: list[str] = []
    for tag in (b"AccessKeyId", b"SecretAccessKey", b"SessionToken"):
        found = re.search(b"<" + tag + b">([^<]+)</" + tag + b">", body)
        if found is None:
            raise HandoffError(f"AWS STS answered without {tag.decode()}")
        values.append(found[1].decode("utf-8"))
    return Credentials(*values)


def _check_agent_url(url: str) -> None:
    """The pod's token goes to this URL, so plain http is only for a local agent."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme == "https" and host:
        return
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host == "localhost"
    if parts.scheme != "http" or not (local or host in _AGENT_HOSTS):
        raise HandoffError(f"${CONTAINER_URI_ENV} names {host!r}, which is not a local agent")


def _from_container_agent(
    env: Mapping[str, str], http: HttpFn, sleep: Callable[[float], None]
) -> Credentials:
    url = env[CONTAINER_URI_ENV]
    _check_agent_url(url)
    headers = {"Accept": "application/json", "User-Agent": "tremor"}
    if env.get(CONTAINER_TOKEN_FILE_ENV):
        headers["Authorization"] = _read_token(
            env[CONTAINER_TOKEN_FILE_ENV], CONTAINER_TOKEN_FILE_ENV
        )
    body = _call(
        "asking the pod identity agent for credentials",
        lambda: http("GET", url, None, headers, False),
        sleep,
    )
    try:
        data = json.loads(body)
        return Credentials(data["AccessKeyId"], data["SecretAccessKey"], data["Token"])
    except (ValueError, KeyError, TypeError) as exc:
        raise HandoffError("the pod identity agent answered without credentials") from exc


def has_workload_identity(env: Mapping[str, str]) -> bool:
    web_identity = env.get(WEB_IDENTITY_FILE_ENV) and env.get(ROLE_ARN_ENV)
    return bool(web_identity or env.get(CONTAINER_URI_ENV))


def resolve_credentials(
    env: Mapping[str, str],
    *,
    region: str,
    http: HttpFn = _http,
    sleep: Callable[[float], None] = time.sleep,
) -> Credentials:
    access, secret = env.get(ACCESS_KEY_ENV), env.get(SECRET_KEY_ENV)
    if access and secret:
        return Credentials(access, secret, env.get(SESSION_TOKEN_ENV) or None)
    if access or secret:
        raise HandoffError(f"set both {ACCESS_KEY_ENV} and {SECRET_KEY_ENV}, or neither")
    if env.get(WEB_IDENTITY_FILE_ENV) and env.get(ROLE_ARN_ENV):
        return _from_web_identity(env, region, http, sleep)
    if env.get(CONTAINER_URI_ENV):
        return _from_container_agent(env, http, sleep)
    raise HandoffError(
        f"no credentials: set {ACCESS_KEY_ENV} and {SECRET_KEY_ENV} from a Secret, or give "
        "the Job's service account workload identity"
    )


# --- signing ------------------------------------------------------------------------------


def _hmac(key: bytes, text: str) -> bytes:
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).digest()


def sign_headers(
    method: str,
    url: str,
    body: bytes,
    headers: Mapping[str, str],
    credentials: Credentials,
    *,
    region: str,
    now: datetime,
) -> dict[str, str]:
    """``headers`` plus a Signature Version 4 ``Authorization`` for S3.

    ``url`` must already be percent-encoded, and any query string sorted by name.
    """
    parts = urlsplit(url)
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    payload = hashlib.sha256(body).hexdigest()
    signed = {**headers, "Host": parts.netloc, "x-amz-content-sha256": payload, "x-amz-date": stamp}
    if credentials.session_token:
        signed["x-amz-security-token"] = credentials.session_token
    canonical = sorted((k.lower(), v.strip()) for k, v in signed.items())
    names = ";".join(k for k, _ in canonical)
    request = "\n".join(
        [
            method,
            parts.path or "/",
            parts.query,
            *(f"{k}:{v}" for k, v in canonical),
            "",
            names,
            payload,
        ]
    )
    scope = f"{stamp[:8]}/{region}/s3/aws4_request"
    digest = hashlib.sha256(request.encode("utf-8")).hexdigest()
    key = b"AWS4" + credentials.secret_key.encode("utf-8")
    for part in (stamp[:8], region, "s3", "aws4_request"):
        key = _hmac(key, part)
    signature = _hmac(key, "\n".join(["AWS4-HMAC-SHA256", stamp, scope, digest])).hex()
    signed["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={credentials.access_key}/{scope},"
        f"SignedHeaders={names},Signature={signature}"
    )
    return signed


# --- the store ----------------------------------------------------------------------------


class _Bucket:
    """One prefix of an S3-compatible bucket, and how to sign a request to it."""

    def __init__(
        self,
        name: str,
        *,
        region: str | None = None,
        endpoint: str | None = None,
        prefix: str = "",
        environ: Mapping[str, str] | None = None,
        http: HttpFn = _http,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self.name = name
        self.region = region or DEFAULT_REGION
        self.prefix = f"{prefix}/" if prefix else ""
        if endpoint:
            self._base = f"{endpoint.rstrip('/')}/{name}"
        elif "." in name:
            # A dotted name does not match the wildcard certificate as a host name.
            self._base = f"https://s3.{self.region}.{_dns_suffix(self.region)}/{name}"
        else:
            self._base = f"https://{name}.s3.{self.region}.{_dns_suffix(self.region)}"
        self._env = os.environ if environ is None else environ
        self._http = http
        self._sleep = sleep
        self._clock = clock

    def _credentials(self) -> Credentials:
        return resolve_credentials(
            self._env, region=self.region, http=self._http, sleep=self._sleep
        )

    def _request(
        self,
        what: str,
        method: str,
        target: str,
        credentials: Credentials,
        *,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        http: HttpFn | None = None,
    ) -> bytes:
        """Send one signed request to ``target``, an encoded path below the bucket."""
        url = f"{self._base}/{target}"
        sender = http or self._http

        def send() -> tuple[int, bytes]:
            signed = sign_headers(
                method,
                url,
                body or b"",
                {**(headers or {}), "User-Agent": "tremor"},
                credentials,
                region=self.region,
                now=self._clock(),
            )
            return sender(method, url, body, signed, True)

        return _call(f"{what} bucket {self.name}", send, self._sleep)


class BucketStore(_Bucket):
    """Where a run Job puts its report."""

    kind = "bucket"

    def check(self) -> None:
        self._put(f"{self.prefix}{CHECK_OBJECT}", b"ok\n", self._credentials())

    def put(self, report: RunReport) -> str:
        base = f"{self.prefix}{report.experiment}/{report.run}"
        # Looked up again rather than kept from the check: a long run can outlive them.
        credentials = self._credentials()
        for name, body in report.in_order():
            self._put(f"{base}/{name}", body, credentials)
        return f"s3://{self.name}/{base}"

    def _put(self, key: str, body: bytes, credentials: Credentials) -> None:
        kind = _CONTENT_TYPES.get(Path(key).suffix, "text/plain")
        self._request(
            "writing to",
            "PUT",
            quote(key, safe=_KEY_SAFE),
            credentials,
            body=body,
            headers={"Content-Type": kind},
        )


class BucketReader(_Bucket):
    """Reads the reports run Jobs put under the prefix. For the console."""

    _cached: tuple[float, Credentials] | None = None

    def _reused_credentials(self) -> Credentials:
        now = time.monotonic()
        if self._cached is None or now - self._cached[0] > CREDENTIALS_REUSE_SECONDS:
            self._cached = (now, self._credentials())
        return self._cached[1]

    def _get(self, target: str, limit: int) -> bytes:
        http = partial(_http, limit=limit) if self._http is _http else self._http
        return self._request("reading from", "GET", target, self._reused_credentials(), http=http)

    def list(self) -> dict[str, str]:
        """Every key under the prefix, without the prefix, mapped to its ETag."""
        found: dict[str, str] = {}
        token: str | None = None
        for _ in range(MAX_LIST_PAGES):
            query = {"list-type": "2", "prefix": self.prefix}
            if token is not None:
                query["continuation-token"] = token
            encoded = "&".join(f"{k}={quote(v, safe='-_.~')}" for k, v in sorted(query.items()))
            page = self._get(f"?{encoded}", MAX_LIST_BYTES)
            if b"</ListBucketResult>" not in page:
                raise HandoffError(f"bucket {self.name} answered a listing Tremor cannot read")
            for item in _CONTENTS.findall(page):
                key, etag = _xml(item, "Key"), _xml(item, "ETag")
                if key is not None and key.startswith(self.prefix):
                    found[key[len(self.prefix) :]] = etag or ""
            token = _xml(page, "NextContinuationToken")
            if token is None:
                return found
        raise HandoffError(
            f"bucket {self.name} holds more than {MAX_LIST_PAGES * 1000} objects under the "
            "prefix; add a lifecycle rule that removes old reports"
        )

    def get(self, key: str, *, limit: int) -> bytes:
        """The object's body. An answer of more than ``limit`` bytes comes back cut short."""
        return self._get(quote(f"{self.prefix}{key}", safe=_KEY_SAFE), limit)
