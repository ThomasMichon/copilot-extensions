from __future__ import annotations

from pathlib import Path

import pytest

from agent_dispatch import config
from agent_dispatch import procutil
from agent_dispatch import telemetry
from agent_dispatch.install_paths import installation_suffix, worktrees_registry_dir
from agent_dispatch.managed_runtime import managed_runtime_root
from agent_dispatch.registrar_discovery import registrar_dir
from agent_dispatch.registrar_registry import registrar_dropins_dir


def test_scoped_installations_derive_distinct_local_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    first = tmp_path / "install-a"
    second = tmp_path / "install-b"
    for name in (
        "AGENT_DISPATCH_RUN_DIR",
        "AGENT_DISPATCH_ROUTING_DIR",
        "AGENT_DISPATCH_OVERRIDES",
        "AGENT_DISPATCH_REGISTRAR_DIR",
        "AGENT_DISPATCH_REGISTRAR_DROPINS_DIR",
        "AGENT_DISPATCH_MANAGED_RUNTIME_ROOT",
    ):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(first))
    first_paths = {
        "install_suffix": installation_suffix(),
        "run_dir": config.run_dir(),
        "db": config.default_db_path(),
        "routing": config.routing_dir(),
        "overrides": config.overrides_path(),
        "registrar": registrar_dir(),
        "dropins": registrar_dropins_dir(),
        "runtime_root": procutil.runtime_root(),
        "telemetry": telemetry._default_config_path(),
        "managed_runtimes": managed_runtime_root(),
    }

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(second))
    second_paths = {
        "install_suffix": installation_suffix(),
        "run_dir": config.run_dir(),
        "db": config.default_db_path(),
        "routing": config.routing_dir(),
        "overrides": config.overrides_path(),
        "registrar": registrar_dir(),
        "dropins": registrar_dropins_dir(),
        "runtime_root": procutil.runtime_root(),
        "telemetry": telemetry._default_config_path(),
        "managed_runtimes": managed_runtime_root(),
    }

    assert first_paths["install_suffix"]
    assert second_paths["install_suffix"]
    assert first_paths["install_suffix"] != second_paths["install_suffix"]
    assert first_paths["managed_runtimes"] == first / "mr"
    assert second_paths["managed_runtimes"] == second / "mr"
    assert {
        key for key in first_paths if first_paths[key] != second_paths[key]
    } == set(first_paths)


def test_app_footprint_dispatch_ignores_stale_legacy_install_dir_override_under_new_selector(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_dispatch import install_paths

    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    app_root = suite / "apps" / "agent-dispatch"
    legacy_root = home / ".agent-dispatch"
    suite.mkdir(parents=True)
    app_root.mkdir(parents=True)

    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(install_paths, "_running_application_install_dir", lambda: app_root)

    # Without selector=new, an explicit legacy AGENT_DISPATCH_INSTALL_DIR is still honored.
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(legacy_root))
    assert install_paths.install_dir() == legacy_root
    assert install_paths.sibling_install_dir("agent-worktrees") == home / ".agent-worktrees"

    # With selector=new, a running apps/agent-dispatch slot ignores stale legacy override
    # and resolves siblings + registrar supervisor profile root under apps/.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    assert install_paths.install_dir() == app_root
    assert install_paths.sibling_install_dir("agent-worktrees") == suite / "apps" / "agent-worktrees"
    assert install_paths.sibling_install_dir("agent-bridge") == suite / "apps" / "agent-bridge"

    from agent_dispatch import registrar_discovery

    assert registrar_discovery.install_dir() == app_root

    # Custom non-legacy override and explicit COPILOT_EXTENSIONS_CONTEXT stay on the
    # filesystem-free fast path without touching _running_application_install_dir().
    def _forbid_slot_probe() -> Path | None:
        raise AssertionError("custom/cell override must not probe running application slot")

    monkeypatch.setattr(install_paths, "_running_application_install_dir", _forbid_slot_probe)
    custom = tmp_path / "custom-dispatch"
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(custom))
    assert install_paths.install_dir() == custom
    assert registrar_discovery.install_dir() == custom

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(legacy_root))
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(tmp_path / "cell" / "install.json"))
    assert install_paths.install_dir() == legacy_root
    assert registrar_discovery.install_dir() == legacy_root


@pytest.mark.parametrize("selection", ("legacy", "new"))
def test_ordinary_dispatch_uses_selected_state_and_registry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selection: str,
) -> None:
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    (suite / "install-footprint").write_text(selection + "\n", encoding="ascii")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for name in ("AGENT_DISPATCH_INSTALL_DIR", "AGENT_DISPATCH_HOME", "AGENT_DISPATCH_RUN_DIR",
                 "AGENT_DISPATCH_REGISTRAR_DIR"):
        monkeypatch.delenv(name, raising=False)
    selected = home / ".agent-dispatch" if selection == "legacy" else suite / "apps" / "agent-dispatch"
    registry = home / ".agent-worktrees" if selection == "legacy" else suite / "registry"

    assert config.default_db_path() == selected / "tasks.db"
    assert config.run_dir() == selected / "run"
    assert registrar_dir() == selected / "registrar"
    assert worktrees_registry_dir(tmp_path / "non-app-install") == registry

    override = tmp_path / "profile-suite" / "apps" / "agent-dispatch"
    monkeypatch.setenv("AGENT_DISPATCH_HOME", str(override))
    assert config.run_dir() == override / "run"
    assert worktrees_registry_dir() == override.parent.parent / "registry"
    assert not override.exists()

