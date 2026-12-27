"""Verify registrar discovery and invalidation use the same selected registry."""

from __future__ import annotations

from pathlib import Path

import plugin_activation
import pytest

from agent_dispatch import _registrar_plugin_cache as cache


@pytest.mark.parametrize("selection", ["legacy", "new", "custom", "explicit", "app-install"])
def test_activation_and_invalidation_share_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: str,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("AGENT_HOME", str(home))
    for name in ("AGENT_WORKTREES_HOME", "AGENT_DISPATCH_INSTALL_DIR", "AGENT_DISPATCH_HOME"):
        monkeypatch.delenv(name, raising=False)
    suite = home / ".copilot-extensions"
    suite.mkdir()
    (suite / "install-footprint").write_text("legacy\n" if selection in {"legacy", "app-install"} else "new\n")
    legacy = home / ".agent-worktrees"
    active = suite / "registry"
    if selection == "legacy":
        active = legacy
    elif selection == "custom":
        custom = tmp_path / "custom"
        marker = custom / ".copilot-extensions" / "install-footprint"
        marker.parent.mkdir(parents=True)
        marker.write_text("new\n")
        monkeypatch.setenv("AGENT_HOME", str(custom))
        active = marker.parent / "registry"
    elif selection == "explicit":
        active = tmp_path / "explicit"
        monkeypatch.setenv("AGENT_WORKTREES_HOME", str(active))
    elif selection == "app-install":
        separate_suite = tmp_path / "separate-suite"
        app = separate_suite / "apps" / "agent-dispatch"
        app.mkdir(parents=True)
        monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(app))
        active = separate_suite / "registry"

    watched = cache._base_watch_paths(tmp_path / "dropins")
    assert active / "projects.yaml" in watched
    if selection == "app-install":
        assert legacy / "projects.yaml" not in watched

    calls: list[Path] = []
    def observe(*, worktrees_home: Path) -> None:
        calls.append(worktrees_home)

    monkeypatch.setattr(plugin_activation, "resolve_active_plugins", observe)
    cache.resolve_selected_active_plugins()
    assert calls == [active]

    registry = tmp_path / "dropins"
    retained: cache.RegistrarDiscoveryCache[str] = cache.RegistrarDiscoveryCache()
    retained.put(registry, walk_plugins=True, report="valid", watched_extra=[])
    assert retained.get(registry, walk_plugins=True) == "valid"
    active.mkdir(parents=True, exist_ok=True)
    (active / "projects.yaml").write_text("changed\n")
    assert retained.get(registry, walk_plugins=True) is None
