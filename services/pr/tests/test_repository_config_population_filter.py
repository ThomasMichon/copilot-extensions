"""Strict admission tests for opt-in ADO population_filter on repository-local/v1."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from pr_filters import Expression

from agent_pull_requests_service.repository_config import RepositoryConfig

USER_UUID = "11111111-1111-1111-1111-111111111111"
GROUP_UUID = "22222222-2222-2222-2222-222222222222"
ADO_REPO = "Project/repository"


def _short_root(tmp_path: Path) -> Path:
    # RepositoryConfig.parse is passive (never creates root) and enforces <= 100-byte socket paths.
    return Path(tmp_path.anchor) / "pr-cfg-test"


def _base_config(root: Path, *, provider: str = "azure-devops", repo: str = ADO_REPO) -> dict[str, Any]:
    endpoint = (
        "https://dev.azure.com/example"
        if provider == "azure-devops"
        else "https://api.github.com"
        if provider == "github"
        else "https://forge.example"
    )
    return {
        "protocol": "agent-pull-requests.repository-cache/v1",
        "socket": str(root / "local.sock"),
        "peers": [{"uid": 1000, "principal": "reader"}],
        "repositories": [{
            "target": "ado-repo",
            "identity": {
                "namespace": "test",
                "provider": provider,
                "endpoint": endpoint,
                "account": "reader",
                "repo": repo,
            },
            "prefix": [sys.executable],
            "credential_command": [sys.executable, "-m", "fixture"],
            "source_config": str(root / "native.yaml"),
        }],
        "bindings": [{"principal": "reader", "target": "ado-repo", "consumer": "consumer"}],
    }


def _bounded_ado_filter(repo: str = ADO_REPO) -> dict[str, Any]:
    return {
        "protocol": "agent-pull-requests.filters/v1",
        "where": {
            "all": [
                {"repo": [repo]},
                {
                    "any": [
                        {"assigned": {"users": [USER_UUID]}},
                        {"assigned": {"groups": [GROUP_UUID]}},
                    ]
                },
            ]
        },
    }


def test_ado_population_filter_inline_and_file_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_pull_requests_service.repository_config.sys.platform", "linux")
    root = _short_root(tmp_path)
    raw = _base_config(root)
    raw["repositories"][0]["population_filter"] = _bounded_ado_filter()

    parsed = RepositoryConfig.parse(raw, "test", root)
    assert not root.exists()
    obs = parsed.observations[0]
    assert isinstance(obs.population_filter, Expression)
    assert obs.repository_identity is not None
    assert obs.repository_identity.provider == "azure-devops"

    # Validated absolute JSON file path is also accepted.
    filter_file = tmp_path / "ado-filter.json"
    filter_file.write_text(json.dumps(_bounded_ado_filter()), encoding="utf-8")
    raw_file = _base_config(root)
    raw_file["repositories"][0]["population_filter"] = str(filter_file)
    parsed_file = RepositoryConfig.parse(raw_file, "test", root)
    assert parsed_file.observations[0].population_filter == obs.population_filter


def test_ado_without_population_filter_remains_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_pull_requests_service.repository_config.sys.platform", "linux")
    root = _short_root(tmp_path)
    raw = _base_config(root, provider="azure-devops")
    with pytest.raises(ValueError, match="unselected population driver unsupported"):
        RepositoryConfig.parse(raw, "test", root)


@pytest.mark.parametrize("provider", ["github", "gitea"])
def test_population_filter_rejected_for_github_and_gitea(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str,
) -> None:
    monkeypatch.setattr("agent_pull_requests_service.repository_config.sys.platform", "linux")
    root = _short_root(tmp_path)
    raw = _base_config(root, provider=provider, repo="owner/repo")
    raw["repositories"][0]["population_filter"] = _bounded_ado_filter("owner/repo")
    with pytest.raises(ValueError, match="population_filter is supported only for azure-devops"):
        RepositoryConfig.parse(raw, "test", root)


@pytest.mark.parametrize("unfiltered", [
    {
        "protocol": "agent-pull-requests.filters/v1",
        "where": {"repo": [ADO_REPO]},
    },
    {
        "protocol": "agent-pull-requests.filters/v1",
        "where": {
            "any": [
                {"assigned": {"users": [USER_UUID]}},
                {"repo": [ADO_REPO]},
            ]
        },
    },
    {
        "protocol": "agent-pull-requests.filters/v1",
        "where": {
            "all": [
                {"repo": [ADO_REPO]},
                {"publication": ["published"]},
            ]
        },
    },
])
def test_population_filter_rejects_unfiltered_none_query_cover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unfiltered: dict[str, Any],
) -> None:
    monkeypatch.setattr("agent_pull_requests_service.repository_config.sys.platform", "linux")
    root = _short_root(tmp_path)
    raw = _base_config(root)
    raw["repositories"][0]["population_filter"] = unfiltered
    with pytest.raises(ValueError, match="unfiltered repository scan \\[None\\] is forbidden"):
        RepositoryConfig.parse(raw, "test", root)


@pytest.mark.parametrize("bad_value", [None, False, True, 42, "relative/filter.json"])
def test_population_filter_rejects_invalid_types_and_relative_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_value: object,
) -> None:
    monkeypatch.setattr("agent_pull_requests_service.repository_config.sys.platform", "linux")
    root = _short_root(tmp_path)
    raw = _base_config(root)
    raw["repositories"][0]["population_filter"] = bad_value
    with pytest.raises(ValueError):
        RepositoryConfig.parse(raw, "test", root)


def test_population_filter_rejected_under_filtered_protocol(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_pull_requests_service.repository_config.sys.platform", "linux")
    root = _short_root(tmp_path)
    raw = _base_config(root)
    raw["protocol"] = "agent-pull-requests.filtered-population/v1"
    raw["definitions"] = {}
    raw["sponsors"] = []
    raw["repositories"][0]["population_filter"] = _bounded_ado_filter()
    with pytest.raises(ValueError, match="explicit unfiltered protocol selection"):
        RepositoryConfig.parse(raw, "test", root, filtered=True)


def test_pulls_views_parses_standalone_and_with_residual_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_pull_requests_service.repository_config.sys.platform", "linux")
    root = _short_root(tmp_path)
    raw = _base_config(root)
    raw["repositories"][0]["pulls_views"] = ["customQuery2", "AssignedToMe"]
    parsed = RepositoryConfig.parse(raw, "test", root)
    assert parsed.observations[0].pulls_views == ("customQuery2", "AssignedToMe")
    assert parsed.observations[0].population_filter is not None

    # Residual publication filter (which would otherwise have an unbounded REST cover) is allowed with pulls_views.
    raw["repositories"][0]["population_filter"] = {
        "protocol": "agent-pull-requests.filters/v1",
        "where": {"all": [{"repo": [ADO_REPO]}, {"publication": ["published"]}]},
    }
    parsed2 = RepositoryConfig.parse(raw, "test", root)
    assert parsed2.observations[0].pulls_views == ("customQuery2", "AssignedToMe")

    # Reject invalid / duplicate view IDs.
    raw["repositories"][0]["pulls_views"] = ["customQuery2", "customQuery2"]
    with pytest.raises(ValueError, match="invalid or duplicate pulls_views"):
        RepositoryConfig.parse(raw, "test", root)

