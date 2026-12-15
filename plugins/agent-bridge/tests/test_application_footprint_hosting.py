"""Standalone application-footprint hosting policy and Worktrees registry resolution."""

from __future__ import annotations

from pathlib import Path

import pytest
from repository_policy import AgentHostingError

from agent_bridge import hosting_policy
from agent_bridge.agent_registry import (
    discover_local_agents,
    load_elevated_projects,
    resolve_repo_remote,
)


def _deny(repo: Path, text: str = "expose_agent: false\n") -> None:
    policy = repo / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(text, encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "source"
    path.mkdir()
    (path / ".git").mkdir()
    return path


def test_application_footprint_root_enforces_base_policy_without_cell_context(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_root = tmp_path / ".copilot-extensions" / "apps" / "agent-bridge"
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr("agent_bridge.session_lifecycle_cli._agent_bridge_owner_root", lambda: app_root)
    assert hosting_policy.marketplace_id() == ""
    hosting_policy.require_path_hosting(repo)

    _deny(repo)
    with pytest.raises(AgentHostingError, match="expose_agent: false"):
        hosting_policy.require_path_hosting(repo)

    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "/invalid/install.json")
    with pytest.raises(AgentHostingError, match="invalid installation context"):
        hosting_policy.require_path_hosting(repo)


def test_application_footprint_discovers_local_agents_from_suite_registry(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    app_root = suite / "apps" / "agent-bridge"
    registry = suite / "registry"
    legacy = home / ".agent-worktrees"
    registry.mkdir(parents=True)
    legacy.mkdir(parents=True)
    (legacy / "projects.yaml").write_text(
        f"projects:\n  stale:\n    anchor: {repo}\n    expose_agent: true\n",
        encoding="utf-8",
    )
    (legacy / "repos.yaml").write_text(
        "repos:\n  source:\n    remote: https://example.com/stale/source.git\n",
        encoding="utf-8",
    )
    (registry / "projects.yaml").write_text(
        f"projects:\n  source:\n    anchor: {repo}\n    expose_agent: true\n    requires_admin: true\n",
        encoding="utf-8",
    )
    (registry / "repos.yaml").write_text(
        "repos:\n  source:\n    remote: https://example.com/migrated/source.git\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("AGENT_WORKTREES_PROJECTS_YAML", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_REPOS_YAML", raising=False)
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(app_root))

    discovered = discover_local_agents()
    assert list(discovered) == ["source"]
    assert discovered["source"].cwd == str(repo)
    assert load_elevated_projects() == {"source"}
    assert resolve_repo_remote("source") == "https://example.com/migrated/source.git"

    _deny(repo)
    assert discover_local_agents() == {}
