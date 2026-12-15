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


def test_application_footprint_provider_discovery_uses_migrated_registry_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import os
    import platform
    import subprocess
    import time

    from agent_bridge import cold_store_sources, provider_sources
    from agent_bridge.cold_store_sources import scan_cold_store_registry
    from agent_bridge.provider_sources import scan_provider_registry

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    app_root = suite / "apps" / "agent-bridge"
    registry = suite / "registry"
    legacy = home / ".agent-worktrees"
    copilot_home = home / ".copilot"
    plugin_root = copilot_home / "installed-plugins" / "example-market" / "example-provider"
    project_root = tmp_path / "project-checkout"

    for directory in (
        app_root / "providers.d",
        app_root / "cold-store-providers.d",
        registry,
        legacy,
        plugin_root / "references",
        plugin_root / "bin",
        project_root / ".github" / "copilot",
    ):
        directory.mkdir(parents=True, exist_ok=True)

    remote = "https://example.com/org/demo.git"
    subprocess.run(["git", "init", "-q", str(project_root)], check=True)
    subprocess.run(["git", "-C", str(project_root), "remote", "add", "origin", remote], check=True)

    (copilot_home / "settings.json").write_text(
        json.dumps({"enabledPlugins": {}}), encoding="utf-8",
    )
    source = "example-provider@example-market"
    (plugin_root / "plugin.json").write_text(
        json.dumps({"name": "example-provider", "version": "0.1.0"}), encoding="utf-8",
    )
    shim = plugin_root / "bin" / ("example-provider.cmd" if os.name == "nt" else "example-provider")
    shim.write_text("@echo off\r\n" if os.name == "nt" else "#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        shim.chmod(0o755)
    (plugin_root / "references" / "bridge-provider.json").write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": source,
            "namespace": "example",
            "restricted": False,
            "description": "migrated-bridge",
        }),
        encoding="utf-8",
    )
    (plugin_root / "references" / "cold-store-provider.json").write_text(
        json.dumps({
            "schema_version": 1,
            "plugin": source,
            "capability": "session-fetch",
            "description": "migrated-cold-store",
        }),
        encoding="utf-8",
    )
    (project_root / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {source: True}}),
        encoding="utf-8",
    )
    plat = (
        "windows" if platform.system() == "Windows"
        else ("wsl" if os.environ.get("WSL_DISTRO_NAME") else "linux")
    )
    (legacy / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
    (legacy / "repos.yaml").write_text("repos: {}\n", encoding="utf-8")
    projects_yaml = registry / "projects.yaml"
    projects_yaml.write_text(
        f"projects:\n  demo:\n    anchor: {project_root}\n", encoding="utf-8",
    )
    (registry / "repos.yaml").write_text(
        f"repos:\n  demo:\n    remote: {remote}\n    {plat}: {project_root}\n    class: worktree\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_HOME", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_COLD_STORE_PROVIDERS_DIR", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(app_root))
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(app_root))
    monkeypatch.setenv("AGENT_BRIDGE_DISCOVERY_CACHE_TTL_S", "60")
    provider_sources.clear_provider_discovery_cache()
    cold_store_sources.clear_cold_store_discovery_cache()

    try:
        providers = scan_provider_registry(use_cache=True)
        assert "example" in providers.manifests
        assert scan_provider_registry(use_cache=True) is providers
        cold_stores = scan_cold_store_registry(use_cache=True)
        assert "session-fetch" in cold_stores.manifests
        assert scan_cold_store_registry(use_cache=True) is cold_stores

        # Same-home AGENT_HOME still uses <suite>/registry on an app-footprint install.
        monkeypatch.setenv("AGENT_HOME", str(home))
        provider_sources.clear_provider_discovery_cache()
        cold_store_sources.clear_cold_store_discovery_cache()
        assert "example" in scan_provider_registry(use_cache=True).manifests
        assert "session-fetch" in scan_cold_store_registry(use_cache=True).manifests

        # Only a foreign AGENT_HOME acts as a sandbox override.
        monkeypatch.setenv("AGENT_HOME", str(tmp_path / "sandbox-home"))
        assert "example" not in scan_provider_registry(use_cache=True).manifests
        monkeypatch.setenv("AGENT_HOME", str(home))

        # Editing <suite>/registry/projects.yaml must invalidate the cache for both readers.
        projects_yaml.write_text("projects: {}\n", encoding="utf-8")
        future = time.time() + 5.0
        os.utime(projects_yaml, (future, future))

        providers_after = scan_provider_registry(use_cache=True)
        assert "example" not in providers_after.manifests
        cold_stores_after = scan_cold_store_registry(use_cache=True)
        assert "session-fetch" not in cold_stores_after.manifests
    finally:
        provider_sources.clear_provider_discovery_cache()
        cold_store_sources.clear_cold_store_discovery_cache()
