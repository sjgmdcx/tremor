"""``reports`` in the tool config, and what ``tremor config check`` says about it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from tremor.configcheck import check_config, render_text
from tremor.toolconfig import ToolConfig

BUCKET = {"name": "acme-chaos", "region": "eu-west-1"}


def _reports(**sections: Any) -> ToolConfig:
    return ToolConfig.model_validate({"reports": sections})


def _check(tmp_path: Path, reports: dict[str, Any], env: dict[str, str] | None = None) -> Any:
    path = tmp_path / "tremor.yaml"
    path.write_text(yaml.safe_dump({"reports": reports}), encoding="utf-8")
    path.chmod(0o600)
    return check_config(path, environ=env or {})


def test_reports_are_off_and_kept_by_default() -> None:
    assert ToolConfig().reports.volume is None
    assert ToolConfig().reports.bucket is None
    volume = _reports(volume={"claim": "tremor-reports"}).reports.volume
    assert volume is not None
    assert volume.retention_days is None


@pytest.mark.parametrize(
    "bucket",
    [
        {"name": "acme-chaos"},  # neither region nor endpoint
        {**BUCKET, "name": "Not_A_Bucket"},
        {**BUCKET, "endpoint": "http://minio.example"},
        {**BUCKET, "endpoint": "https://user:pass@minio.example"},
        {**BUCKET, "endpoint": "https://minio.example/some/path"},
        {**BUCKET, "prefix": "/leading"},
        {**BUCKET, "prefix": "a/../b"},
        {**BUCKET, "retentionDays": 30},  # a lifecycle rule on the bucket, not a setting here
        {**BUCKET, "secretAccessKey": "x"},
    ],
)
def test_bad_bucket_settings_are_refused(bucket: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _reports(bucket=bucket)


@pytest.mark.parametrize(
    "volume", [{}, {"claim": "Bad_Name"}, {"claim": "reports", "retentionDays": 0}]
)
def test_bad_volume_settings_are_refused(volume: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _reports(volume=volume)


def test_check_names_the_variables_for_a_key_in_the_file(tmp_path: Path) -> None:
    report = _check(tmp_path, {"bucket": {**BUCKET, "secretAccessKey": "x"}})
    (error,) = report.errors
    assert "AWS_SECRET_ACCESS_KEY" in error.message


def test_check_warns_when_a_bucket_has_no_credentials_here(tmp_path: Path) -> None:
    report = _check(tmp_path, {"bucket": BUCKET})
    assert report.valid
    (warning,) = [w for w in report.warnings if w.key == "reports.bucket"]
    assert "AWS_ACCESS_KEY_ID" in warning.message
    assert "workload identity" in warning.message


@pytest.mark.parametrize(
    "env",
    [
        {"AWS_ACCESS_KEY_ID": "a", "AWS_SECRET_ACCESS_KEY": "b"},
        {"AWS_WEB_IDENTITY_TOKEN_FILE": "/t", "AWS_ROLE_ARN": "arn"},
        {"AWS_CONTAINER_CREDENTIALS_FULL_URI": "http://169.254.170.23/v1/credentials"},
    ],
)
def test_check_accepts_static_keys_or_workload_identity(
    tmp_path: Path, env: dict[str, str]
) -> None:
    report = _check(tmp_path, {"bucket": BUCKET}, env)
    assert not [w for w in report.warnings if w.key == "reports.bucket"]


def test_check_says_where_reports_go_and_for_how_long(tmp_path: Path) -> None:
    text = render_text(
        _check(tmp_path, {"volume": {"claim": "tremor-reports"}, "bucket": {**BUCKET}})
    )
    assert "reports: volume tremor-reports (kept until removed), bucket acme-chaos" in text
    text = render_text(_check(tmp_path, {"volume": {"claim": "r", "retentionDays": 90}}))
    assert "reports: volume r (kept 90 days)" in text
    assert "reports: none, so each run Job's report is lost with its pod" in render_text(
        _check(tmp_path, {})
    )


def test_the_example_config_documents_a_valid_reports_section() -> None:
    text = (Path(__file__).parents[2] / "config" / "tremor.example.yaml").read_text("utf-8")
    block = text[text.index("reports: {}") :].splitlines()[1:]
    lines = [line[1:] for line in block if line.startswith("#   ")]
    config = _reports(**yaml.safe_load("\n".join(lines)))
    assert config.reports.volume is not None
    assert config.reports.bucket is not None
