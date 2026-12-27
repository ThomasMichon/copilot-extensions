"""The related-plugin registry follows the selected Worktrees footprint at read time."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_bridge import related_plugins

_REMOTE = "https://github.com/example/project"


def _registry(path: Path, name: str, anchor: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"repos:\n  {name}:\n    remote: {_REMOTE}\n"
        f"    linux: '{anchor.as_posix()}'\n    windows: '{anchor.as_posix()}'\n",
        encoding="utf-8",
    )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "home"
    profile.mkdir()
    monkeypatch.setattr(Path, "home", lambda: profile)
    for key in (
        "AGENT_HOME", "AGENT_BRIDGE_INSTALL_DIR", "AGENT_BRIDGE_CONFIG_DIR",
        "AGENT_WORKTREES_HOME", "AGENT_WORKTREES_REPOS_YAML",
    ):
        monkeypatch.delenv(key, raising=False)
    return profile


def test_anchor_and_remote_match_follow_selection_without_legacy_fallback(home: Path) -> None:
    suite = home / ".copilot-extensions"
    current = suite / "registry" / "repos.yaml"
    _registry(home / ".agent-worktrees" / "repos.yaml", "legacy", home / "legacy-anchor")
    _registry(current, "selected", home / "selected-anchor")
    selector = suite / "install-footprint"

    assert related_plugins._registered_project(_REMOTE) == "legacy"
    assert related_plugins._registry_anchor("legacy") == home / "legacy-anchor"
    selector.write_text("new\n", encoding="ascii")
    assert related_plugins._registered_project(_REMOTE) == "selected"
    assert related_plugins._registry_anchor("selected") == home / "selected-anchor"
    assert related_plugins._registry_anchor("legacy") is None

    current.unlink()
    assert related_plugins._registered_project(_REMOTE) is None
    assert related_plugins._registry_anchor("legacy") is None
    selector.write_text("invalid\n", encoding="ascii")
    assert related_plugins._registered_project(_REMOTE) is None

    selector.write_text("legacy\n", encoding="ascii")
    assert related_plugins._registered_project(_REMOTE) == "legacy"


def test_related_registry_preserves_custom_suite_and_explicit_overrides(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    suite = home / "scoped-suite"
    _registry(suite / "registry" / "repos.yaml", "scoped", home / "scoped-anchor")
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(suite / "apps" / "agent-bridge"))
    assert related_plugins._registered_project(_REMOTE) == "scoped"
    assert related_plugins._registry_anchor("scoped") == home / "scoped-anchor"

    override = home / "independent-registry"
    _registry(override / "repos.yaml", "directory", home / "dir-anchor")
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(override))
    assert related_plugins._registered_project(_REMOTE) == "directory"

    file = home / "explicit-repos.yaml"
    _registry(file, "file", home / "file-anchor")
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(file))
    assert related_plugins._registered_project(_REMOTE) == "file"
    assert related_plugins._registry_anchor("file") == home / "file-anchor"
