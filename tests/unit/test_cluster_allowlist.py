"""allowedContexts entries may name a cluster by its kube-system UID."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tremor.cluster import ClusterIdentityError
from tremor.configcheck import check_config, render_text
from tremor.toolconfig import (
    ContextNotAllowedError,
    ToolConfig,
    allowed_names,
    check_cluster_pin,
    check_context_allowed,
    effective_allowlist,
)

UID = "3f1c2a34-9b1d-4a53-8a70-0f6f3d1f6f10"
OTHER = "aaaaaaaa-0000-4000-8000-000000000001"


def _config(*entries: object) -> ToolConfig:
    return ToolConfig.model_validate({"allowedContexts": list(entries)})


def _reads(uid: str) -> Callable[[], str]:
    return lambda: uid


def _never() -> str:
    raise AssertionError("the cluster must not be contacted")


def _unreadable() -> str:
    raise ClusterIdentityError("403 Forbidden")


def test_a_plain_name_is_checked_without_contacting_the_cluster() -> None:
    config = _config("kind-tremor", {"clusterUid": UID})
    check_context_allowed("kind-tremor", config, _never)


def test_a_uid_allows_the_cluster_under_any_context_name() -> None:
    config = _config({"clusterUid": UID})
    check_context_allowed("renamed-locally", config, _reads(UID))
    with pytest.raises(ContextNotAllowedError, match=OTHER):
        check_context_allowed("renamed-locally", config, _reads(OTHER))


def test_a_pinned_name_must_reach_its_cluster() -> None:
    config = _config({"name": "staging", "clusterUid": UID})
    check_context_allowed("staging", config, _reads(UID))
    with pytest.raises(ContextNotAllowedError, match=r"pinned.*" + UID):
        check_context_allowed("staging", config, _reads(OTHER))


def test_a_pinned_name_does_not_allow_the_cluster_under_another_name() -> None:
    config = _config({"name": "staging", "clusterUid": UID})
    with pytest.raises(ContextNotAllowedError, match="allowlist"):
        check_context_allowed("other", config, _never)


def test_a_plain_entry_does_not_loosen_a_pin() -> None:
    config = _config("staging", {"name": "staging", "clusterUid": UID})
    with pytest.raises(ContextNotAllowedError, match="pinned"):
        check_context_allowed("staging", config, _reads(OTHER))


def test_a_name_may_be_pinned_to_several_clusters() -> None:
    config = _config(
        {"name": "in-cluster", "clusterUid": UID}, {"name": "in-cluster", "clusterUid": OTHER}
    )
    check_context_allowed("in-cluster", config, _reads(OTHER))


@pytest.mark.parametrize("entry", [{"clusterUid": UID}, {"name": "x", "clusterUid": UID}])
def test_an_unreadable_identity_is_refused(entry: dict[str, str]) -> None:
    with pytest.raises(ContextNotAllowedError, match="403 Forbidden"):
        check_context_allowed("x", _config(entry), _unreadable)


def test_an_unknown_context_name_is_still_refused() -> None:
    with pytest.raises(ContextNotAllowedError, match="cannot tell"):
        check_context_allowed(None, _config({"clusterUid": UID}), _reads(UID))


def test_a_pin_alone_says_nothing_about_other_contexts() -> None:
    entries = _config({"name": "staging", "clusterUid": UID}, {"clusterUid": UID}).allowed_contexts
    check_cluster_pin("other", entries, _never)
    check_cluster_pin(None, entries, _never)
    check_cluster_pin("staging", entries, _reads(UID))
    with pytest.raises(ContextNotAllowedError, match="pinned"):
        check_cluster_pin("staging", entries, _reads(OTHER))


def test_extra_names_from_a_flag_join_the_list_and_keep_the_pins() -> None:
    config = _config("b", {"name": "staging", "clusterUid": UID})
    entries = effective_allowlist(config, ["a", "staging"])
    assert allowed_names(entries) == ["a", "b", "staging"]
    with pytest.raises(ContextNotAllowedError, match="pinned"):
        check_cluster_pin("staging", entries, _reads(OTHER))


def test_names_leave_out_entries_that_have_none() -> None:
    assert allowed_names(_config({"clusterUid": UID}).allowed_contexts) == []


def test_uids_are_compared_in_lower_case() -> None:
    check_context_allowed("x", _config({"clusterUid": UID.upper()}), _reads(UID))


def _check(tmp_path: Path, body: str) -> str:
    path = tmp_path / "config.yaml"
    path.write_text(body, encoding="utf-8")
    path.chmod(0o600)
    return render_text(check_config(path, {}))


@pytest.mark.parametrize(
    ("entry", "key", "words"),
    [
        ("{name: a}", "allowedContexts.0.clusterUid", "Field required"),
        ("{clusterUid: not-a-uid}", "allowedContexts.0.clusterUid", "kube-system"),
        (f"{{name: 'a*', clusterUid: {UID}}}", "allowedContexts.0.name", "exact"),
        (f"{{clusterUID: {UID}}}", "allowedContexts.0.clusterUID", "unknown key"),
        ("7", "allowedContexts.0", "context name"),
    ],
)
def test_config_check_names_the_bad_entry(tmp_path: Path, entry: str, key: str, words: str) -> None:
    out = _check(tmp_path, f"allowedContexts: [{entry}]\n")
    lines = [line for line in out.splitlines() if line.startswith("error")]
    assert any(f" {key}: " in line and words in line for line in lines), out


def test_config_check_shows_pins(tmp_path: Path) -> None:
    body = (
        f"allowedContexts: [kind-a, {{name: staging, clusterUid: {UID}}}, {{clusterUid: {OTHER}}}]"
    )
    out = _check(tmp_path, body)
    assert f"allowed contexts: kind-a, staging (cluster {UID}), any name (cluster {OTHER})" in out
