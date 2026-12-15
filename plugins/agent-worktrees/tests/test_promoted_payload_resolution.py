"""Regression tests for resolving plugin payloads from an active promoted-footprint override."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from plugin_resolve import PromotedOverrideError
from plugin_resolve.promoted_override import OVERRIDE_DISABLE_ENV, OVERRIDE_ENV

from agent_worktrees import config as cfg
from agent_worktrees import reconcile, update_runtime, update_runtime_plan


def _write_json(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _make_promoted_footprint(
    root: Path,
    *,
    plugins: dict[str, dict[str, object]],
) -> Path:
    marketplace = root / "marketplace"
    entries = []
    for name, manifest in plugins.items():
        pdir = marketplace / "plugins" / name
        _write_json(pdir / "plugin.json", {"name": name, **manifest})
        entries.append({"name": name, "source": f"./plugins/{name}"})
    _write_json(
        marketplace / ".github" / "plugin" / "marketplace.json",
        {"name": "copilot-extensions", "plugins": entries},
    )
    _write_json(
        root / "promoted-footprint.json",
        {
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "a" * 40,
            "source_tree": "b" * 40,
            "marketplace_dir": "marketplace",
        },
    )
    return root


def _write_override_file(home: Path, footprint_root: Path) -> Path:
    path = home / ".copilot-extensions" / "promoted-footprint-override.json"
    _write_json(
        path,
        {
            "schema": "copilot-extensions.promoted-footprint-override",
            "version": 1,
            "path": str(footprint_root),
        },
    )
    return path


def _make_stale_installed_plugins(copilot_home: Path, plugins: dict[str, str]) -> None:
    for name, version in plugins.items():
        _write_json(
            copilot_home / "installed-plugins" / "copilot-extensions" / name / "plugin.json",
            {"name": name, "version": version, "runtimeScope": "universal"},
        )


def test_promoted_override_file_takes_precedence_over_stale_installed_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    _make_stale_installed_plugins(
        copilot_home,
        {
            "agent-worktrees": "1.46.0-dev1",
            "agent-bridge": "0.22.0-dev1",
            "agent-dispatch": "0.28.0-dev1",
        },
    )
    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={
            "agent-worktrees": {"version": "1.47.2-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.8-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.7-dev1", "runtimeScope": "universal"},
        },
    )
    _write_override_file(home, footprint)

    aw_dir = update_runtime._find_installed_plugin_dir()
    assert aw_dir == (footprint / "marketplace" / "plugins" / "agent-worktrees").resolve()
    bridge_dir = reconcile.core_installed_payload_dir("agent-bridge")
    assert bridge_dir == (footprint / "marketplace" / "plugins" / "agent-bridge").resolve()
    assert reconcile.installed_payload_dir("agent-dispatch") == (
        footprint / "marketplace" / "plugins" / "agent-dispatch"
    ).resolve()
    assert bridge_dir is not None
    assert reconcile.payload_version(bridge_dir) == "0.22.8-dev1"
    # Absent plugin under an active override must NOT silently fall back to stale installed-plugins.
    _make_stale_installed_plugins(copilot_home, {"agent-vault": "0.5.5-dev1"})
    assert reconcile.core_installed_payload_dir("agent-vault") is None


def test_plan_modules_uses_promoted_marketplace_sibling_not_stale_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    _make_stale_installed_plugins(
        copilot_home,
        {"agent-worktrees": "1.46.0-dev1", "agent-bridge": "0.22.0-dev1"},
    )
    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={
            "agent-worktrees": {"version": "1.47.2-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.8-dev1", "runtimeScope": "universal"},
        },
    )
    aw_promoted = footprint / "marketplace" / "plugins" / "agent-worktrees"
    _write_json(
        aw_promoted / "modules.json",
        {"modules": [{"name": "agent-bridge", "source": "agent-bridge"}]},
    )
    bridge_script = footprint / "marketplace" / "plugins" / "agent-bridge" / "scripts" / "install.sh"
    bridge_script.parent.mkdir(parents=True, exist_ok=True)
    bridge_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    _write_override_file(home, footprint)

    plugin_dir = update_runtime._find_installed_plugin_dir()
    assert plugin_dir is not None
    steps = update_runtime_plan.plan_modules(plugin_dir, "linux", None)
    assert len(steps) == 1
    assert steps[0].name == "agent-bridge"
    assert steps[0].payload == (footprint / "marketplace" / "plugins" / "agent-bridge").resolve()
    assert steps[0].target_version == "0.22.8-dev1"


def test_isolated_copilot_home_does_not_inherit_ambient_override_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    isolated_copilot = tmp_path / "isolated-copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: isolated_copilot)

    _make_stale_installed_plugins(isolated_copilot, {"agent-bridge": "0.22.0-dev1"})
    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={"agent-bridge": {"version": "0.22.8-dev1", "runtimeScope": "universal"}},
    )
    _write_override_file(home, footprint)

    assert reconcile.core_installed_payload_dir("agent-bridge") == (
        isolated_copilot / "installed-plugins" / "copilot-extensions" / "agent-bridge"
    )
    # Explicit env override still applies even when COPILOT_HOME is isolated.
    monkeypatch.setenv(OVERRIDE_ENV, str(footprint))
    assert reconcile.core_installed_payload_dir("agent-bridge") == (
        footprint / "marketplace" / "plugins" / "agent-bridge"
    ).resolve()


def test_invalid_promoted_override_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    _make_stale_installed_plugins(copilot_home, {"agent-worktrees": "1.46.0-dev1"})
    bad_root = tmp_path / "raw-source"
    (bad_root / ".changefiles").mkdir(parents=True)
    _write_override_file(home, bad_root)

    with pytest.raises(PromotedOverrideError):
        reconcile.core_installed_payload_dir("agent-worktrees")
    with pytest.raises(PromotedOverrideError):
        update_runtime._find_installed_plugin_dir()


def test_disable_env_restores_installed_plugins_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.setenv(OVERRIDE_DISABLE_ENV, "1")
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    _make_stale_installed_plugins(copilot_home, {"agent-worktrees": "1.46.0-dev1"})
    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={"agent-worktrees": {"version": "1.47.2-dev1", "runtimeScope": "universal"}},
    )
    _write_override_file(home, footprint)

    assert update_runtime._find_installed_plugin_dir() == (
        copilot_home / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    )
