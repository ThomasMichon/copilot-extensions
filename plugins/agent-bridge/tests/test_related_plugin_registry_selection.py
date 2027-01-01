"""The related-plugin registry follows the selected Worktrees footprint at read time."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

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
        "AGENT_BRIDGE_HOME", "AGENT_WORKTREES_HOME", "AGENT_WORKTREES_REPOS_YAML",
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


@pytest.mark.parametrize("override", ["AGENT_BRIDGE_INSTALL_DIR", "AGENT_BRIDGE_HOME"])
def test_relative_application_home_does_not_read_machine_global_registry(
    home: Path, monkeypatch: pytest.MonkeyPatch, override: str,
) -> None:
    monkeypatch.chdir(home)
    _registry(home / ".agent-worktrees" / "repos.yaml", "legacy", home / "legacy-anchor")
    scoped = home / "custom" / "registry" / "repos.yaml"
    monkeypatch.setenv(override, "./custom/apps/./agent-bridge")

    assert related_plugins._registered_project(_REMOTE) is None
    _registry(scoped, "custom", home / "custom-anchor")
    assert related_plugins._registered_project(_REMOTE) == "custom"
    assert related_plugins._registry_anchor("custom") == home / "custom-anchor"


@pytest.mark.parametrize("layered", [False, True])
def test_related_plan_does_not_mix_registry_observations_when_selection_changes(
    home: Path, monkeypatch: pytest.MonkeyPatch, layered: bool,
) -> None:
    suite = home / ".copilot-extensions"
    selector = suite / "install-footprint"
    paths = (home / ".agent-worktrees" / "repos.yaml", suite / "registry" / "repos.yaml")
    for name, path in zip(("legacy", "selected"), paths):
        anchor = home / f"{name}-anchor"
        _registry(path, name, anchor)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"  controller:\n    linux: '{anchor}'\n    windows: '{anchor}'\n")
        document = anchor / ".agent-worktrees" / "related.yaml"
        document.parent.mkdir(parents=True)
        document.write_text(
            f"related:\n  {name}:\n    plugins: [sample-{name}@example]\n",
            encoding="utf-8",
        )
    reads: list[Path] = []
    topologies: list[bool] = []
    load = related_plugins._load_yaml

    def load_yaml(path: Path) -> dict[str, Any] | None:
        data = load(path)
        if path in paths:
            reads.append(path)
        if path == paths[0]:
            selector.write_text("new\n", encoding="ascii")
        return data

    def load_config() -> SimpleNamespace:
        topologies.append(True)
        return SimpleNamespace(topologies={"controller": SimpleNamespace()})

    monkeypatch.setattr(related_plugins, "_load_yaml", load_yaml)
    monkeypatch.setattr(related_plugins, "load_config", load_config)
    monkeypatch.setattr(related_plugins, "_plugin_roots", lambda _: [])
    monkeypatch.setattr(related_plugins, "_read_layered_related", lambda _: None)
    getter = (
        related_plugins.declared_related_plugins if layered
        else related_plugins.related_plugins_for_repo
    )
    assert [p.source for p in getter(_REMOTE, match_registered_remote=True)] == [
        "sample-legacy@example",
    ]
    assert [p.source for p in getter(_REMOTE, match_registered_remote=True)] == [
        "sample-selected@example",
    ]
    assert reads == list(paths)
    assert len(topologies) == 2
