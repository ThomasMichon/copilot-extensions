from __future__ import annotations

from pathlib import Path
import sys

import pytest

from agent_bridge import config
from agent_bridge import elevated
from agent_bridge import provider_sources
from agent_bridge import runtime_version
from agent_bridge import telemetry
from agent_bridge._plugin_provider_discovery import selected_worktrees_registry_dir
from agent_bridge.install_paths import (
    effective_config_dir,
    elevated_task_name,
    install_dir,
    installation_suffix,
    scheduled_task_name,
    systemd_unit_name,
    uses_application_install_dir,
    worktrees_registry_dir,
)


def test_scoped_installations_derive_distinct_local_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    first = tmp_path / "install-a"
    second = tmp_path / "install-b"
    for name in (
        "AGENT_BRIDGE_INSTALL_DIR",
        "AGENT_BRIDGE_CONFIG_DIR",
        "AGENT_BRIDGE_PROVIDERS_DIR",
    ):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(first))
    first_paths = {
        "install_dir": install_dir(),
        "config_dir": effective_config_dir(),
        "db": config.default_db_path(),
        "providers": provider_sources.providers_dir(),
        "runtime_version": runtime_version.install_dir(),
        "telemetry": telemetry._default_config_path(),
        "scheduled_task": scheduled_task_name(),
        "systemd_unit": systemd_unit_name(),
        "elevated_task": elevated_task_name(),
        "elevated_dir": elevated.elevated_dir(),
        "suffix": installation_suffix(),
    }

    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(second))
    second_paths = {
        "install_dir": install_dir(),
        "config_dir": effective_config_dir(),
        "db": config.default_db_path(),
        "providers": provider_sources.providers_dir(),
        "runtime_version": runtime_version.install_dir(),
        "telemetry": telemetry._default_config_path(),
        "scheduled_task": scheduled_task_name(),
        "systemd_unit": systemd_unit_name(),
        "elevated_task": elevated_task_name(),
        "elevated_dir": elevated.elevated_dir(),
        "suffix": installation_suffix(),
    }

    assert first_paths["suffix"]
    assert second_paths["suffix"]
    assert first_paths["suffix"] != second_paths["suffix"]
    assert first_paths["providers"] == first / "providers.d"
    assert second_paths["providers"] == second / "providers.d"
    assert first_paths["db"] == first / "sessions.db"
    assert second_paths["db"] == second / "sessions.db"
    assert {
        key for key in first_paths if first_paths[key] != second_paths[key]
    } == set(first_paths)


def test_application_footprint_install_dir_and_worktrees_registry_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    app_root = home / ".copilot-extensions" / "apps" / "agent-bridge"
    legacy_root = home / ".agent-bridge"
    cell_root = home / ".copilot-extensions" / "marketplaces" / "demo" / "plugins" / "agent-bridge"
    custom_root = tmp_path / "custom"

    assert uses_application_install_dir(app_root) is True
    assert worktrees_registry_dir(app_root) == home / ".copilot-extensions" / "registry"

    for non_app in (legacy_root, cell_root, custom_root, home / ".copilot-extensions" / "apps" / "other"):
        assert uses_application_install_dir(non_app) is False
        assert worktrees_registry_dir(non_app) == home / ".agent-worktrees"


def test_application_footprint_slot_auto_detects_install_dir_without_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import agent_bridge.install_paths as ip

    home = tmp_path / "home"
    app_root = home / ".copilot-extensions" / "apps" / "agent-bridge"
    venv = app_root / "versions" / "0.22.28-dev1" / ".venv"
    module_file = venv / "Lib" / "site-packages" / "agent_bridge" / "install_paths.py"
    module_file.parent.mkdir(parents=True)
    module_file.write_text("", encoding="utf-8")

    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(sys, "prefix", str(venv))
    monkeypatch.setattr(ip, "__file__", str(module_file))

    assert install_dir() == app_root.resolve()
    assert effective_config_dir() == app_root.resolve()

    explicit_cfg = tmp_path / "explicit-cfg"
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(explicit_cfg))
    assert install_dir() == app_root.resolve()
    assert effective_config_dir() == explicit_cfg


@pytest.mark.parametrize("selection", ("legacy", "new"))
def test_ordinary_bridge_uses_selected_state_and_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selection: str,
) -> None:
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text(selection + "\n", encoding="ascii")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for name in (
        "AGENT_HOME", "AGENT_BRIDGE_INSTALL_DIR", "AGENT_BRIDGE_HOME", "AGENT_BRIDGE_CONFIG_DIR",
        "AGENT_BRIDGE_PROVIDERS_DIR", "AGENT_WORKTREES_HOME",
    ):
        monkeypatch.delenv(name, raising=False)
    selected = home / ".agent-bridge" if selection == "legacy" else suite / "apps" / "agent-bridge"
    registry = home / ".agent-worktrees" if selection == "legacy" else suite / "registry"

    assert config.default_db_path() == selected / "sessions.db"
    assert provider_sources.providers_dir() == selected / "providers.d"
    assert selected_worktrees_registry_dir() == registry

    scoped_profile = tmp_path / "scoped"
    scoped_suite = scoped_profile / ".copilot-extensions"
    scoped_suite.mkdir(parents=True)
    (scoped_suite / "install-footprint").write_text("new\n", encoding="ascii")
    monkeypatch.setenv("AGENT_HOME", str(scoped_profile))
    assert selected_worktrees_registry_dir() == scoped_suite / "registry"

    app_override = scoped_suite / "apps" / "agent-bridge"
    monkeypatch.delenv("AGENT_HOME")
    monkeypatch.setenv("AGENT_BRIDGE_HOME", str(app_override))
    assert config.default_db_path() == app_override / "sessions.db"
    assert selected_worktrees_registry_dir() == scoped_suite / "registry"
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(tmp_path / "explicit-registry"))
    assert selected_worktrees_registry_dir() == tmp_path / "explicit-registry"
