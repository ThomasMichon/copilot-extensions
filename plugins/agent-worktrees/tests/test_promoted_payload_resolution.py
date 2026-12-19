"""Regression tests for resolving plugin payloads from an active promoted-footprint override."""

from __future__ import annotations

import argparse
import errno
import json
import os
import sys
from pathlib import Path

import pytest
from plugin_resolve import PromotedOverrideError
from plugin_resolve.promoted_override import OVERRIDE_DISABLE_ENV, OVERRIDE_ENV

from agent_worktrees import (
    config as cfg,
    project_update_controller,
    promoted_footprint_overlay as pfo,
    reconcile,
    update_auth_context,
    update_runtime,
    update_runtime_plan,
)
from agent_worktrees._promoted_payload import promoted_marketplace_scope


def _write_json(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _make_promoted_footprint(
    root: Path,
    *,
    plugins: dict[str, dict[str, object]],
    marketplace_rel: str = "marketplace",
) -> Path:
    marketplace = root / marketplace_rel
    entries = []
    for name, manifest in plugins.items():
        pdir = marketplace / "plugins" / name
        _write_json(pdir / "plugin.json", {"name": name, **manifest})
        script = pdir / "scripts" / "install.sh"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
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
            "marketplace_dir": marketplace_rel,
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
        pdir = copilot_home / "installed-plugins" / "copilot-extensions" / name
        _write_json(
            pdir / "plugin.json",
            {"name": name, "version": version, "runtimeScope": "universal"},
        )
        script = pdir / "scripts" / "install.sh"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")


def _rw_lock_free(footprint_root: Path) -> bool:
    lock_path = footprint_root.parent / f".{footprint_root.name}.rw.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 1 << 30, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                return False
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return True
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN}:
                return False
            raise
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


def test_dispatch_update_resolves_promoted_payloads_over_stale_installed_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """dispatch_update resolves engine, modules, and registered plugins from promoted marketplace."""
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)

    _make_stale_installed_plugins(
        copilot_home,
        {
            "agent-worktrees": "1.46.0-dev1",
            "agent-bridge": "0.22.0-dev1",
            "agent-dispatch": "0.28.0-dev1",
            "agent-vault": "0.5.5-dev1",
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
    _write_json(
        footprint / "marketplace" / "plugins" / "agent-worktrees" / "modules.json",
        {
            "modules": [
                {"name": "agent-bridge", "source": "agent-bridge"},
                {"name": "agent-vault", "source": "agent-vault"},
            ]
        },
    )
    _write_override_file(home, footprint)

    # Outside a held promoted_marketplace_scope, _find_installed_plugin_dir does not open a transient lease.
    assert update_runtime._find_installed_plugin_dir() == (
        copilot_home / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    )

    def _standalone() -> int:
        plugin_dir = update_runtime._find_installed_plugin_dir()
        assert plugin_dir == (footprint / "marketplace" / "plugins" / "agent-worktrees").resolve()
        targets = {
            "agent-bridge": update_runtime._RegisteredPluginTarget(
                None, update_runtime._PluginActivation.ACTIVE
            ),
            "agent-vault": update_runtime._RegisteredPluginTarget(
                None, update_runtime._PluginActivation.ACTIVE
            ),
            "agent-dispatch": update_runtime._RegisteredPluginTarget(
                None, update_runtime._PluginActivation.ACTIVE
            ),
        }
        engine, modules, registered = update_runtime_plan.plan_portfolio(
            plugin_dir, "linux", None, force=False, targets=targets, force_runtimes=()
        )
        assert engine is not None
        assert engine.payload == (footprint / "marketplace" / "plugins" / "agent-worktrees").resolve()
        assert engine.target_version == "1.47.2-dev1"

        mod_by_name = {step.name: step for step in modules}
        assert mod_by_name["agent-bridge"].payload == (
            footprint / "marketplace" / "plugins" / "agent-bridge"
        ).resolve()
        assert mod_by_name["agent-bridge"].target_version == "0.22.8-dev1"
        # Missing module in active promoted marketplace must block, never fall back to stale installed-plugins.
        assert mod_by_name["agent-vault"].status == "payload not installed"
        assert mod_by_name["agent-vault"].payload == Path()

        assert len(registered) == 1
        assert registered[0].name == "agent-dispatch"
        assert registered[0].payload == (
            footprint / "marketplace" / "plugins" / "agent-dispatch"
        ).resolve()
        assert registered[0].target_version == "0.28.7-dev1"

        # Absent registered plugin must also block instead of falling back to stale installed-plugins.
        missing_reg = update_runtime_plan.plan_registered("agent-vault", "linux", force=False)
        assert missing_reg.status == "payload not installed"
        assert missing_reg.payload == Path()
        return 0

    rc = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone
    )
    assert rc == 0


def test_isolated_copilot_home_suppresses_override_and_preserves_host_overlays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Isolated COPILOT_HOME suppresses host override without retiring host ledger-owned overlays."""
    home = tmp_path / "home"
    isolated_copilot = tmp_path / "isolated-copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: isolated_copilot)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(pfo, "_ensure_git_ignored", lambda _checkout: None)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)

    _make_stale_installed_plugins(
        isolated_copilot,
        {"agent-worktrees": "1.46.0-dev1", "agent-bridge": "0.22.0-dev1"},
    )
    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={
            "agent-worktrees": {"version": "1.47.2-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.8-dev1", "runtimeScope": "universal"},
        },
    )
    _write_override_file(home, footprint)

    # Stamp a real ledger-owned overlay on a host checkout under the active host override.
    checkout = tmp_path / "host-checkout"
    (checkout / ".git" / "info").mkdir(parents=True)
    with promoted_marketplace_scope(home=home, copilot_home=home / ".copilot") as host_override:
        assert host_override is not None
        pfo.sync_checkout_overlay(checkout, override=host_override, ensure_trust=False)
    settings_local = checkout / ".github" / "copilot" / "settings.local.json"
    assert settings_local.is_file()
    original_overlay = settings_local.read_text(encoding="utf-8")

    # Running dispatch_update under an isolated COPILOT_HOME must:
    # 1. Resolve payloads from isolated_copilot/installed-plugins (not host promoted override), AND
    # 2. Never retire the host's ledger-owned settings.local.json overlay during acquisition.
    def _isolated_standalone() -> int:
        assert update_runtime._find_installed_plugin_dir() == (
            isolated_copilot / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
        )
        step = update_runtime_plan.plan_registered("agent-bridge", "linux", force=False)
        assert step.payload == (
            isolated_copilot / "installed-plugins" / "copilot-extensions" / "agent-bridge"
        )
        assert step.target_version == "0.22.0-dev1"
        with pfo.promoted_acquisition_contexts([checkout], fallback_resolver=lambda: None) as ctx_map:
            assert ctx_map == {}
        return 0

    rc = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _isolated_standalone
    )
    assert rc == 0
    assert settings_local.is_file()
    assert settings_local.read_text(encoding="utf-8") == original_overlay

    # Explicit env override still applies even when COPILOT_HOME is isolated.
    monkeypatch.setenv(OVERRIDE_ENV, str(footprint))
    step_explicit = update_runtime_plan.plan_registered("agent-bridge", "linux", force=False)
    assert step_explicit.payload == (footprint / "marketplace" / "plugins" / "agent-bridge").resolve()
    assert step_explicit.target_version == "0.22.8-dev1"


def test_disable_env_restores_installed_plugins_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.setenv(OVERRIDE_DISABLE_ENV, "1")
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)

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
    _write_override_file(home, footprint)

    def _standalone() -> int:
        assert update_runtime._find_installed_plugin_dir() == (
            copilot_home / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
        )
        step = update_runtime_plan.plan_registered("agent-bridge", "linux", force=False)
        assert step.payload == (
            copilot_home / "installed-plugins" / "copilot-extensions" / "agent-bridge"
        )
        return 0

    rc = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone
    )
    assert rc == 0


def test_invalid_promoted_override_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)

    _make_stale_installed_plugins(copilot_home, {"agent-worktrees": "1.46.0-dev1"})
    bad_root = tmp_path / "raw-source"
    (bad_root / ".changefiles").mkdir(parents=True)
    _write_override_file(home, bad_root)

    rc = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, lambda: 0
    )
    assert rc == 1
    with pytest.raises(PromotedOverrideError):
        update_runtime_plan.plan_registered("agent-worktrees", "linux", force=False)


def test_promoted_scope_holds_read_lease_blocking_concurrent_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)

    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={"agent-worktrees": {"version": "1.47.2-dev1", "runtimeScope": "universal"}},
    )
    _write_override_file(home, footprint)

    observed_free_inside: list[bool] = []

    def _standalone() -> int:
        assert update_runtime._find_installed_plugin_dir() == (
            footprint / "marketplace" / "plugins" / "agent-worktrees"
        ).resolve()
        observed_free_inside.append(_rw_lock_free(footprint))
        return 0

    rc = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone
    )
    assert rc == 0
    assert observed_free_inside == [False]
    assert _rw_lock_free(footprint) is True


def test_two_repository_plan_portfolio_resolves_and_retains_target_repo_b_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repo A invocation + Repo B target resolves B, retains B's lease, and blocks missing module in B."""
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={
            "agent-worktrees": {"version": "1.47.1-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.1-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.1-dev1", "runtimeScope": "universal"},
        },
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "footprint-b",
        plugins={
            "agent-worktrees": {"version": "1.47.9-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.9-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.9-dev1", "runtimeScope": "universal"},
        },
    )
    footprint_b_no_bridge = _make_promoted_footprint(
        tmp_path / "footprint-b-no-bridge",
        plugins={
            "agent-worktrees": {"version": "1.47.9-dev1", "runtimeScope": "universal"},
        },
    )
    for fp in (footprint_a, footprint_b, footprint_b_no_bridge):
        _write_json(
            fp / "marketplace" / "plugins" / "agent-worktrees" / "modules.json",
            {"modules": [{"name": "agent-bridge", "source": "agent-bridge"}]},
        )

    _write_override_file(home, footprint_a)
    repo_a = tmp_path / "repo-a"
    repo_a.mkdir()
    repo_b = tmp_path / "repo-b"
    _write_json(
        repo_b / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (footprint_b / "marketplace").as_posix(),
                    }
                }
            }
        },
    )
    repo_b_missing = tmp_path / "repo-b-missing"
    _write_json(
        repo_b_missing / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (footprint_b_no_bridge / "marketplace").as_posix(),
                    }
                }
            }
        },
    )
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: repo_a)

    observed_b_lock_after_plan: list[bool] = []

    def _standalone() -> int:
        plugin_dir = update_runtime._find_installed_plugin_dir()
        assert plugin_dir == (footprint_a / "marketplace" / "plugins" / "agent-worktrees").resolve()
        targets = {
            "agent-bridge": update_runtime._RegisteredPluginTarget(
                repo_b, update_runtime._PluginActivation.ACTIVE
            ),
            "agent-dispatch": update_runtime._RegisteredPluginTarget(
                repo_b, update_runtime._PluginActivation.ACTIVE
            ),
        }
        _engine, modules, registered = update_runtime_plan.plan_portfolio(
            plugin_dir, "linux", None, force=False, targets=targets, force_runtimes=()
        )
        assert len(modules) == 1
        assert modules[0].payload == (footprint_b / "marketplace" / "plugins" / "agent-bridge").resolve()
        assert modules[0].target_version == "0.22.9-dev1"
        assert len(registered) == 1
        assert registered[0].payload == (footprint_b / "marketplace" / "plugins" / "agent-dispatch").resolve()
        assert registered[0].target_version == "0.28.9-dev1"
        observed_b_lock_after_plan.append(_rw_lock_free(footprint_b))

        # Missing module in target repo B's footprint blocks instead of falling back to A.
        steps_missing = update_runtime_plan.plan_modules(
            plugin_dir,
            "linux",
            None,
            targets={
                "agent-bridge": update_runtime._RegisteredPluginTarget(
                    repo_b_missing, update_runtime._PluginActivation.ACTIVE
                ),
            },
        )
        assert len(steps_missing) == 1
        assert steps_missing[0].status == "payload not installed"
        assert steps_missing[0].payload == Path()
        return 0

    rc = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone
    )
    assert rc == 0
    assert observed_b_lock_after_plan == [False]
    assert _rw_lock_free(footprint_b) is True

    # Reverse direction: enclosing scope is repo B (selects B), nested repo C (no local marketplace) uses machine default A.
    repo_c = tmp_path / "repo-c"
    repo_c.mkdir()
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: repo_b)

    def _standalone_b_enclosing_c() -> int:
        assert update_runtime._find_installed_plugin_dir() == (
            footprint_b / "marketplace" / "plugins" / "agent-worktrees"
        ).resolve()
        step_c = update_runtime_plan.plan_registered(
            "agent-dispatch", "linux", force=False, gate_context=repo_c
        )
        assert step_c.payload == (footprint_a / "marketplace" / "plugins" / "agent-dispatch").resolve()
        assert step_c.target_version == "0.28.1-dev1"
        return 0

    rc2 = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_b_enclosing_c
    )
    assert rc2 == 0


def test_ledger_owned_stale_overlay_follows_switched_machine_override_and_generation_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale ledger-owned B overlay follows switched machine override A; generation layout resolves cleanly."""
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(pfo, "_ensure_git_ignored", lambda _checkout: None)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={"agent-bridge": {"version": "0.22.1-dev1", "runtimeScope": "universal"}},
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "footprint-b",
        plugins={"agent-bridge": {"version": "0.22.9-dev1", "runtimeScope": "universal"}},
        marketplace_rel="generations/gen-2/marketplace",
    )
    _write_override_file(home, footprint_b)

    checkout = tmp_path / "checkout"
    (checkout / ".git" / "info").mkdir(parents=True)
    with promoted_marketplace_scope(home=home, copilot_home=copilot_home) as ov_b:
        assert ov_b is not None
        pfo.sync_checkout_overlay(checkout, override=ov_b, ensure_trust=False)

    # Switch machine override B -> A while checkout still has stale ledger-owned B stamp.
    _write_override_file(home, footprint_a)
    step_a = update_runtime_plan.plan_registered(
        "agent-bridge", "linux", force=False, gate_context=checkout
    )
    assert step_a.payload == (footprint_a / "marketplace" / "plugins" / "agent-bridge").resolve()
    assert step_a.target_version == "0.22.1-dev1"

    # Operator-pinned generation layout (not in ledger) resolves cleanly to footprint_b!
    pinned_repo = tmp_path / "pinned-repo"
    _write_json(
        pinned_repo / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (footprint_b / "generations" / "gen-2" / "marketplace").as_posix(),
                    }
                }
            }
        },
    )
    step_b = update_runtime_plan.plan_registered(
        "agent-bridge", "linux", force=False, gate_context=pinned_repo
    )
    assert step_b.payload == (
        footprint_b / "generations" / "gen-2" / "marketplace" / "plugins" / "agent-bridge"
    ).resolve()
    assert step_b.target_version == "0.22.9-dev1"


def test_acquisition_and_planning_share_single_leased_selection_across_mid_run_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If override switches A->B mid-run, acquisition and planning both stay on leased A."""
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(pfo, "_ensure_git_ignored", lambda _checkout: None)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={"agent-bridge": {"version": "0.22.1-dev1", "runtimeScope": "universal"}},
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "footprint-b",
        plugins={"agent-bridge": {"version": "0.22.9-dev1", "runtimeScope": "universal"}},
    )
    _write_override_file(home, footprint_a)

    repo = tmp_path / "repo"
    (repo / ".git" / "info").mkdir(parents=True)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: repo)

    def _standalone() -> int:
        _write_override_file(home, footprint_b)
        with pfo.promoted_acquisition_contexts([repo], fallback_resolver=lambda: None) as ctx_map:
            assert ctx_map[repo] == repo
        settings_local = json.loads(
            (repo / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")
        )
        stamped = Path(
            settings_local["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
        ).resolve()
        assert stamped == (footprint_a / "marketplace").resolve()
        step = update_runtime_plan.plan_registered(
            "agent-bridge", "linux", force=False, gate_context=repo
        )
        assert step.payload == (footprint_a / "marketplace" / "plugins" / "agent-bridge").resolve()
        assert step.target_version == "0.22.1-dev1"
        return 0

    rc = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone
    )
    assert rc == 0


def test_namespaced_cell_skips_promoted_override_and_preserves_installed_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explicit COPILOT_EXTENSIONS_CONTEXT and active namespaced cells keep installed-plugins paths."""
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)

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
    _write_json(
        footprint / "marketplace" / "plugins" / "agent-worktrees" / "modules.json",
        {"modules": [{"name": "agent-bridge", "source": "agent-bridge"}]},
    )
    _write_override_file(home, footprint)

    # 1. Config-selected namespaced cell on agent-bridge & agent-dispatch (no COPILOT_EXTENSIONS_CONTEXT).
    cell_receipt = tmp_path / "cell" / "install.json"
    cell_root = tmp_path / "cell" / "root"
    cell_receipt.parent.mkdir(parents=True, exist_ok=True)
    cell_receipt.write_text("{}", encoding="utf-8")

    orig_resolve = reconcile.resolve_runtime_installation

    def _fake_resolve(plugin_name: str, plugin_dir: Path, **kwargs: object) -> reconcile.RuntimeInstallationResolution:
        if plugin_name in {"agent-bridge", "agent-dispatch"}:
            return reconcile.RuntimeInstallationResolution(
                runtime_root=cell_root,
                context=cell_receipt,
                actual_mode="namespaced",
                desired_mode="namespaced",
                status="ready",
                reason="test-cell",
            )
        return orig_resolve(plugin_name, plugin_dir, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(reconcile, "resolve_runtime_installation", _fake_resolve)

    def _standalone_cell() -> int:
        # agent-worktrees is NOT a namespaced cell -> still resolves promoted payload.
        aw_dir = update_runtime._find_installed_plugin_dir()
        assert aw_dir == (footprint / "marketplace" / "plugins" / "agent-worktrees").resolve()
        # agent-bridge (module) and agent-dispatch (registered) ARE namespaced cells -> keep installed-plugins.
        mod_steps = update_runtime_plan.plan_modules(aw_dir, "linux", None)
        assert len(mod_steps) == 1
        assert mod_steps[0].payload == (
            copilot_home / "installed-plugins" / "copilot-extensions" / "agent-bridge"
        )
        assert mod_steps[0].target_version == "0.22.0-dev1"
        reg_step = update_runtime_plan.plan_registered("agent-dispatch", "linux", force=False)
        assert reg_step.payload == (
            copilot_home / "installed-plugins" / "copilot-extensions" / "agent-dispatch"
        )
        assert reg_step.target_version == "0.28.0-dev1"
        return 0

    rc = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_cell
    )
    assert rc == 0

    # 2. Explicit COPILOT_EXTENSIONS_CONTEXT suppresses promoted override for agent-worktrees too,
    # even when the host override file points to an invalid/corrupt footprint!
    bad_root = tmp_path / "broken-host-footprint"
    (bad_root / ".changefiles").mkdir(parents=True)
    _write_override_file(home, bad_root)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", str(cell_receipt))

    def _standalone_explicit_cell() -> int:
        assert update_runtime._find_installed_plugin_dir() == (
            copilot_home / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
        )
        step = update_runtime_plan.plan_registered("agent-dispatch", "linux", force=False)
        assert step.payload == (
            copilot_home / "installed-plugins" / "copilot-extensions" / "agent-dispatch"
        )
        return 0

    rc_cell = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_explicit_cell
    )
    assert rc_cell == 0


def test_global_target_uses_acquired_context_and_acquisition_holds_target_b_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Global targets follow acquisition context (not invocation repo B) and acquisition holds B's lease."""
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(pfo, "_ensure_git_ignored", lambda _checkout: None)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={
            "agent-worktrees": {"version": "1.47.1-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.1-dev1", "runtimeScope": "universal"},
        },
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "footprint-b",
        plugins={
            "agent-worktrees": {"version": "1.47.9-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.9-dev1", "runtimeScope": "universal"},
        },
    )
    _write_override_file(home, footprint_a)

    repo_a = tmp_path / "repo-a"
    (repo_a / ".git" / "info").mkdir(parents=True)
    repo_b = tmp_path / "repo-b"
    (repo_b / ".git" / "info").mkdir(parents=True)
    _write_json(
        repo_b / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (footprint_b / "marketplace").as_posix(),
                    }
                }
            }
        },
    )

    # 1. Enclosing scope is repo A; acquisition for target repo B holds B's read lock DURING acquisition!
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: repo_a)
    b_free_during_acq: list[bool] = []

    def _standalone_acq_b() -> int:
        with pfo.promoted_acquisition_contexts([repo_b], fallback_resolver=lambda: repo_a) as ctx_map:
            assert ctx_map[repo_b] == repo_b
            b_free_during_acq.append(_rw_lock_free(footprint_b))
        # B's lease also remains retained on the enclosing dispatch_update scope after acquisition.
        b_free_during_acq.append(_rw_lock_free(footprint_b))
        return 0

    rc_acq = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_acq_b
    )
    assert rc_acq == 0
    assert b_free_during_acq == [False, False]
    assert _rw_lock_free(footprint_b) is True

    # 1b. Missing (non-None) checkout falls back to repo B -> B's read lease is held during acquisition
    # AND planning for that same missing checkout reuses B instead of drifting back to machine footprint A.
    missing_checkout = tmp_path / "deleted-checkout"

    def _standalone_missing_checkout() -> int:
        with pfo.promoted_acquisition_contexts([missing_checkout], fallback_resolver=lambda: repo_b) as ctx_map:
            assert ctx_map[missing_checkout] == repo_b
            assert _rw_lock_free(footprint_b) is False
        assert _rw_lock_free(footprint_b) is False
        step = update_runtime_plan.plan_registered(
            "agent-dispatch", "linux", force=False, gate_context=missing_checkout
        )
        assert step.payload == (footprint_b / "marketplace" / "plugins" / "agent-dispatch").resolve()
        assert step.target_version == "0.28.9-dev1"
        return 0

    rc_missing = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_missing_checkout
    )
    assert rc_missing == 0
    assert _rw_lock_free(footprint_b) is True

    # 2. Enclosing scope is repo B; user-global target (gate_context=None) acquired via fallback repo A
    # plans against A (NOT invocation repo B).
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: repo_b)

    def _standalone_global_a() -> int:
        with pfo.promoted_acquisition_contexts([None], fallback_resolver=lambda: repo_a) as ctx_map:
            assert ctx_map[None] == repo_a
        step = update_runtime_plan.plan_registered("agent-dispatch", "linux", force=False, gate_context=None)
        assert step.payload == (footprint_a / "marketplace" / "plugins" / "agent-dispatch").resolve()
        assert step.target_version == "0.28.1-dev1"
        return 0

    rc_ga = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_global_a
    )
    assert rc_ga == 0

    # 3. Enclosing scope is repo A; user-global target acquired via operator-pinned fallback repo B
    # propagates B into global planning.
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: repo_a)

    def _standalone_global_b() -> int:
        with pfo.promoted_acquisition_contexts([None], fallback_resolver=lambda: repo_b) as ctx_map:
            assert ctx_map[None] == repo_b
        step = update_runtime_plan.plan_registered("agent-dispatch", "linux", force=False, gate_context=None)
        assert step.payload == (footprint_b / "marketplace" / "plugins" / "agent-dispatch").resolve()
        assert step.target_version == "0.28.9-dev1"
        return 0

    rc_gb = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_global_b
    )
    assert rc_gb == 0


def test_stale_pruned_generation_path_heals_and_no_override_skips_cell_probes_and_isolated_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers healable stale paths, zero extra cell probes without override, and isolated auth settings."""
    from agent_worktrees import update_auth_sources

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(pfo, "_ensure_git_ignored", lambda _checkout: None)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)

    # 1. When NO promoted override exists, planning makes zero extra cell probes (only _select_inputs resolves once).
    _make_stale_installed_plugins(copilot_home, {"agent-dispatch": "0.28.0-dev1"})
    resolve_calls: list[str] = []
    orig_resolve = reconcile.resolve_runtime_installation

    def _counting_resolve(plugin_name: str, plugin_dir: Path, **kwargs: object) -> reconcile.RuntimeInstallationResolution:
        resolve_calls.append(plugin_name)
        return orig_resolve(plugin_name, plugin_dir, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(reconcile, "resolve_runtime_installation", _counting_resolve)
    step_no_override = update_runtime_plan.plan_registered("agent-dispatch", "linux", force=False)
    assert step_no_override.payload == (
        copilot_home / "installed-plugins" / "copilot-extensions" / "agent-dispatch"
    )
    assert resolve_calls == ["agent-dispatch"]  # Once inside _select_inputs, zero extra pre-probes.

    # 2. Unindexed checkout pointing at a pruned <footprint>/generations/old/marketplace heals instead of failing.
    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={"agent-dispatch": {"version": "0.28.7-dev1", "runtimeScope": "universal"}},
    )
    _write_override_file(home, footprint)
    stale_checkout = tmp_path / "stale-checkout"
    (stale_checkout / ".git" / "info").mkdir(parents=True)
    _write_json(
        stale_checkout / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (footprint / "generations" / "pruned-old" / "marketplace").as_posix(),
                    }
                }
            }
        },
    )
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: stale_checkout)

    def _standalone_heal() -> int:
        with pfo.promoted_acquisition_contexts([stale_checkout], fallback_resolver=lambda: None) as ctx_map:
            assert ctx_map[stale_checkout] == stale_checkout
        healed = json.loads(
            (stale_checkout / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")
        )
        assert Path(
            healed["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
        ).resolve() == (footprint / "marketplace").resolve()
        step = update_runtime_plan.plan_registered(
            "agent-dispatch", "linux", force=False, gate_context=stale_checkout
        )
        assert step.payload == (footprint / "marketplace" / "plugins" / "agent-dispatch").resolve()
        return 0

    rc_heal = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_heal
    )
    assert rc_heal == 0

    # 3. Isolated COPILOT_HOME with a malformed host override does NOT abort update_auth_sources.settings().
    isolated_copilot = tmp_path / "isolated-copilot"
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: isolated_copilot)
    bad_root = tmp_path / "corrupt-host-footprint"
    (bad_root / ".changefiles").mkdir(parents=True)
    _write_override_file(home, bad_root)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)

    def _standalone_isolated_auth() -> int:
        auth_settings = update_auth_sources.settings(None)
        assert "copilot-extensions" not in auth_settings.marketplaces
        return 0

    rc_iso_auth = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_isolated_auth
    )
    assert rc_iso_auth == 0


def test_none_repo_scope_global_override_settings_json_pin_isolated_b_and_inventory_single_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers repo_dir=None global override, settings.json B pin, isolated B fallback, and inventory single lease."""
    from agent_worktrees import _promoted_payload, installation_updates

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(pfo, "_ensure_git_ignored", lambda _checkout: None)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={
            "agent-worktrees": {"version": "1.47.1-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.1-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.1-dev1", "runtimeScope": "universal"},
        },
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "footprint-b",
        plugins={
            "agent-worktrees": {"version": "1.47.9-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.9-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.9-dev1", "runtimeScope": "universal"},
        },
    )
    _write_override_file(home, footprint_a)

    # Checkout pinning footprint B in committed settings.json (NOT settings.local.json).
    repo_b_settings_json = tmp_path / "repo-b-settings-json"
    (repo_b_settings_json / ".git" / "info").mkdir(parents=True)
    _write_json(
        repo_b_settings_json / ".github" / "copilot" / "settings.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (footprint_b / "marketplace").as_posix(),
                    }
                }
            }
        },
    )

    # 1. Enclosing scope has repo_dir=None; acquisition uses fallback repo_b_settings_json.
    #    - Must NOT overwrite repo_b_settings_json with an A settings.local.json overlay.
    #    - Subsequent plan_registered(..., gate_context=None) must return B (not A via identical-key shortcut).
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)

    def _standalone_none_repo_b_fallback() -> int:
        with pfo.promoted_acquisition_contexts(
            [None], fallback_resolver=lambda: repo_b_settings_json
        ) as ctx_map:
            assert ctx_map[None] == repo_b_settings_json
        assert not (repo_b_settings_json / ".github" / "copilot" / "settings.local.json").exists()
        step = update_runtime_plan.plan_registered(
            "agent-dispatch", "linux", force=False, gate_context=None
        )
        assert step.payload == (footprint_b / "marketplace" / "plugins" / "agent-dispatch").resolve()
        assert step.target_version == "0.28.9-dev1"
        return 0

    rc1 = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_none_repo_b_fallback
    )
    assert rc1 == 0

    # 2. When a B-pinned checkout cannot be used directly (forced read_repo_settings failure during
    #    materialization), the isolated fallback directory must be stamped with B, NOT machine footprint A.
    from plugin_resolve import read_repo_settings as orig_read
    from plugin_resolve.promoted_override import (
        resolve_leased_promoted_marketplace_override as orig_lease,
    )

    read_calls = 0

    def _fail_second_read(repo_dir: Path) -> object:
        nonlocal read_calls
        read_calls += 1
        if read_calls >= 2:
            raise OSError("simulated settings read denial")
        return orig_read(repo_dir)

    monkeypatch.setattr(_promoted_payload, "read_repo_settings", _fail_second_read)
    monkeypatch.setattr(
        pfo,
        "sync_checkout_overlay",
        lambda *_a, **_kw: (_ for _ in ()).throw(pfo.PromotedFootprintOverlayError("denied")),
    )
    with pfo.promoted_acquisition_contexts([repo_b_settings_json], fallback_resolver=lambda: None) as ctx_map:
        iso_dir = ctx_map[repo_b_settings_json]
        assert iso_dir is not None and iso_dir != repo_b_settings_json
        iso_settings = json.loads(
            (iso_dir / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")
        )
        assert Path(
            iso_settings["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
        ).resolve() == (footprint_b / "marketplace").resolve()
    monkeypatch.setattr(_promoted_payload, "read_repo_settings", orig_read)

    # 3. installation_updates.inventory() acquires/validates the promoted override ONCE across all runtimes.
    _make_stale_installed_plugins(
        copilot_home,
        {
            "agent-worktrees": "1.46.0-dev1",
            "agent-bridge": "0.22.0-dev1",
            "agent-dispatch": "0.28.0-dev1",
        },
    )
    monkeypatch.setattr(
        update_runtime,
        "_registered_plugin_targets",
        lambda: {
            "agent-bridge": update_runtime._RegisteredPluginTarget(
                None, update_runtime._PluginActivation.ACTIVE
            ),
            "agent-dispatch": update_runtime._RegisteredPluginTarget(
                None, update_runtime._PluginActivation.ACTIVE
            ),
        },
    )
    lease_calls = 0

    def _counting_lease(*args: object, **kwargs: object) -> object:
        nonlocal lease_calls
        lease_calls += 1
        return orig_lease(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(_promoted_payload, "resolve_leased_promoted_marketplace_override", _counting_lease)
    inv = installation_updates.inventory()
    rows = {row["id"]: row for row in inv["entries"]}
    assert rows["agent-worktrees"]["payload"] == "1.47.1-dev1"
    assert rows["agent-bridge"]["payload"] == "0.22.1-dev1"
    assert rows["agent-dispatch"]["payload"] == "0.28.1-dev1"
    assert lease_calls == 1


def test_update_target_blocks_disabled_payload_to_runtime_transition_and_updates_promoted_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """update_target checks enablement against promoted payload and executes promoted module payload."""
    from agent_worktrees import installation_updates

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)

    # Stale installed-plugins has disabled plugin agent-extra as payload-only ("none") and stale agent-bridge.
    _make_stale_installed_plugins(
        copilot_home,
        {"agent-worktrees": "1.46.0-dev1", "agent-bridge": "0.22.0-dev1"},
    )
    _write_json(
        copilot_home / "installed-plugins" / "copilot-extensions" / "agent-extra" / "plugin.json",
        {"name": "agent-extra", "version": "0.1.0-dev1", "runtimeScope": "none"},
    )
    # Promoted marketplace promotes agent-extra to runtimeScope="universal" and updates agent-bridge to 0.22.8-dev1.
    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={
            "agent-worktrees": {"version": "1.47.2-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.8-dev1", "runtimeScope": "universal"},
            "agent-extra": {"version": "0.2.0-dev1", "runtimeScope": "universal"},
        },
    )
    _write_json(
        footprint / "marketplace" / "plugins" / "agent-worktrees" / "modules.json",
        {"modules": [{"name": "agent-bridge", "source": "agent-bridge"}]},
    )
    _write_override_file(home, footprint)

    executed: list[update_runtime_plan.RuntimeUpdateStep] = []
    monkeypatch.setattr(
        update_runtime,
        "_registered_plugin_targets",
        lambda: {
            "agent-bridge": update_runtime._RegisteredPluginTarget(
                None, update_runtime._PluginActivation.ACTIVE
            ),
            "agent-extra": update_runtime._RegisteredPluginTarget(
                None, update_runtime._PluginActivation.INACTIVE
            ),
        },
    )
    monkeypatch.setattr(update_runtime, "_refresh_marketplace", lambda _m, *, cwd=None: True)
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda _n, _m, *, cwd=None: "OK")

    def _record_step(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        executed.append(step)
        return "OK"

    monkeypatch.setattr(update_runtime, "_execute_runtime_step", _record_step)

    # 1. Disabled agent-extra gained a universal runtime in the promoted payload -> MUST block without running installer!
    rc_disabled = project_update_controller.dispatch_update(
        argparse.Namespace(target="agent-extra"),
        lambda _a: 0,
        lambda _a: None,
        lambda: installation_updates.update_target("agent-extra"),
    )
    assert rc_disabled == 1
    assert executed == []

    # 2. Enabled module agent-bridge runs against the promoted 0.22.8-dev1 module payload (not stale 0.22.0-dev1).
    rc_mod = project_update_controller.dispatch_update(
        argparse.Namespace(target="agent-bridge"),
        lambda _a: 0,
        lambda _a: None,
        lambda: installation_updates.update_target("agent-bridge"),
    )
    assert rc_mod == 0
    assert len(executed) == 1
    assert executed[0].phase == "module_update"
    assert executed[0].payload == (footprint / "marketplace" / "plugins" / "agent-bridge").resolve()
    assert executed[0].target_version == "0.22.8-dev1"


def test_pinned_prior_generation_unregistered_payload_only_admission_and_ab_global_update_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers gen-1 pin after gen-2 promotion, unregistered payload-only rejection, and A/B user-global update_target."""
    from agent_worktrees import installation_updates

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(pfo, "_ensure_git_ignored", lambda _checkout: None)

    # 1. Root has BOTH gen-1 and gen-2, with promoted-footprint.json pointing at gen-2.
    #    An operator pin to generations/gen-1/marketplace must validate & resolve to gen-1 under the root lease!
    gen_root = tmp_path / "gen-footprint"
    _make_promoted_footprint(
        gen_root,
        plugins={"agent-dispatch": {"version": "0.28.1-dev1", "runtimeScope": "universal"}},
        marketplace_rel="generations/gen-1/marketplace",
    )
    _make_promoted_footprint(
        gen_root,
        plugins={
            "agent-dispatch": {"version": "0.28.2-dev1", "runtimeScope": "universal"},
            "never-installed-docs": {"version": "0.1.0-dev1", "runtimeScope": "none"},
        },
        marketplace_rel="generations/gen-2/marketplace",
    )
    _write_override_file(home, gen_root)

    pinned_gen1_repo = tmp_path / "pinned-gen1"
    _write_json(
        pinned_gen1_repo / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (gen_root / "generations" / "gen-1" / "marketplace").as_posix(),
                    }
                }
            }
        },
    )
    step_gen1 = update_runtime_plan.plan_registered(
        "agent-dispatch", "linux", force=False, gate_context=pinned_gen1_repo
    )
    assert step_gen1.payload == (
        gen_root / "generations" / "gen-1" / "marketplace" / "plugins" / "agent-dispatch"
    ).resolve()
    assert step_gen1.target_version == "0.28.1-dev1"

    # 2. Unregistered, never-installed payload-only plugin in promoted marketplace MUST NOT be admitted by update_target!
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)
    monkeypatch.setattr(update_runtime, "_registered_plugin_targets", lambda: {})
    refresh_cwds: list[Path | None] = []

    def _record_refresh(_m: str, *, cwd: Path | None = None) -> bool:
        refresh_cwds.append(cwd)
        return True

    monkeypatch.setattr(update_runtime, "_refresh_marketplace", _record_refresh)
    rc_uninstalled = installation_updates.update_target("never-installed-docs")
    assert rc_uninstalled == 1
    assert refresh_cwds == []

    # 3. User-global update_target(None context) invoked from checkout B (pinned to B) while machine override is A:
    #    acquisition uses mapped context and planning matches the exact same footprint!
    footprint_a = _make_promoted_footprint(
        tmp_path / "fp-a",
        plugins={
            "agent-worktrees": {"version": "1.47.1-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.1-dev1", "runtimeScope": "universal"},
        },
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "fp-b",
        plugins={
            "agent-worktrees": {"version": "1.47.9-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.9-dev1", "runtimeScope": "universal"},
        },
    )
    _write_override_file(home, footprint_a)
    checkout_b = tmp_path / "checkout-b"
    (checkout_b / ".git" / "info").mkdir(parents=True)
    _write_json(
        checkout_b / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (footprint_b / "marketplace").as_posix(),
                    }
                }
            }
        },
    )
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: checkout_b)
    monkeypatch.setattr(update_runtime, "_project_update_context", lambda: checkout_b)
    monkeypatch.setattr(
        update_runtime,
        "_registered_plugin_targets",
        lambda: {
            "agent-dispatch": update_runtime._RegisteredPluginTarget(
                None, update_runtime._PluginActivation.ACTIVE
            ),
        },
    )
    acq_cwds: list[Path | None] = []
    executed_steps: list[update_runtime_plan.RuntimeUpdateStep] = []

    def _record_update_one(_n: str, _m: str, *, cwd: Path | None = None) -> str:
        acq_cwds.append(cwd)
        return "OK"

    def _record_exec(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        executed_steps.append(step)
        return "OK"

    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", _record_update_one)
    monkeypatch.setattr(update_runtime, "_execute_runtime_step", _record_exec)
    rc_ab = project_update_controller.dispatch_update(
        argparse.Namespace(target="agent-dispatch"),
        lambda _a: 0,
        lambda _a: None,
        lambda: installation_updates.update_target("agent-dispatch"),
    )
    assert rc_ab == 0
    assert acq_cwds == [checkout_b]
    assert len(executed_steps) == 1
    assert executed_steps[0].payload == (
        footprint_b / "marketplace" / "plugins" / "agent-dispatch"
    ).resolve()
    assert executed_steps[0].target_version == "0.28.9-dev1"


def test_ordinary_directory_marketplace_and_full_update_engine_acquisition_healing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers ordinary directory marketplace without promoted-footprint.json and full-update engine acquisition healing."""
    from agent_worktrees import update_acquisition, update_cli

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(pfo, "_ensure_git_ignored", lambda _checkout: None)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={
            "agent-worktrees": {"version": "1.47.1-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.1-dev1", "runtimeScope": "universal"},
        },
    )
    _write_override_file(home, footprint_a)

    # 1. Ordinary operator-owned directory marketplace (NO promoted-footprint.json, even with .changefiles).
    ordinary_mp = tmp_path / "dev-checkout-marketplace"
    (ordinary_mp / ".changefiles").mkdir(parents=True)
    _write_json(
        ordinary_mp / "plugins" / "agent-dispatch" / "plugin.json",
        {"name": "agent-dispatch", "version": "0.29.0-dev1", "runtimeScope": "universal"},
    )
    script = ordinary_mp / "plugins" / "agent-dispatch" / "scripts" / "install.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    _write_json(
        ordinary_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-dispatch", "source": "./plugins/agent-dispatch"}],
        },
    )
    dev_repo = tmp_path / "dev-repo"
    (dev_repo / ".git" / "info").mkdir(parents=True)
    _write_json(
        dev_repo / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": ordinary_mp.as_posix()}
                }
            }
        },
    )
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: dev_repo)

    def _standalone_ordinary() -> int:
        with pfo.promoted_acquisition_contexts([dev_repo], fallback_resolver=lambda: None) as ctx_map:
            assert ctx_map[dev_repo] == dev_repo
        step = update_runtime_plan.plan_registered(
            "agent-dispatch", "linux", force=False, gate_context=dev_repo
        )
        assert step.payload == (ordinary_mp / "plugins" / "agent-dispatch").resolve()
        assert step.target_version == "0.29.0-dev1"
        return 0

    rc_ord = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_ordinary
    )
    assert rc_ord == 0

    # 2. Full-update engine acquisition in _update_in_plugin_steps heals a pruned generation path BEFORE acquire() runs!
    stale_engine_repo = tmp_path / "stale-engine-repo"
    (stale_engine_repo / ".git" / "info").mkdir(parents=True)
    _write_json(
        stale_engine_repo / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (footprint_a / "generations" / "pruned-gen" / "marketplace").as_posix(),
                    }
                }
            }
        },
    )
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: stale_engine_repo)
    monkeypatch.setattr(update_runtime, "_project_update_context", lambda: stale_engine_repo)
    observed_at_acquire: list[Path] = []

    def _fake_inner_acquire(
        _name: str, _mkt: str, _copilot: str, *, cwd: Path | None = None,
        engine: bool = False, **_kwargs: object,
    ) -> str:
        assert engine is True
        assert cwd == stale_engine_repo
        data = json.loads(
            (stale_engine_repo / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")
        )
        observed_at_acquire.append(
            Path(data["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]).resolve()
        )
        return "OK"

    monkeypatch.setattr(update_acquisition, "_acquire", _fake_inner_acquire)
    engine_args = argparse.Namespace(
        phase="payloads", plugin=["agent-worktrees"], runtime_sources=None, target=None,
    )
    rc_engine = project_update_controller.dispatch_update(
        engine_args,
        lambda _a: 0,
        lambda _a: None,
        lambda: update_cli._update_in_plugin_steps(engine_args),
    )
    assert rc_engine == 0
    assert observed_at_acquire == [(footprint_a / "marketplace").resolve()]


def test_source_kind_edit_mid_run_checkout_switch_and_distinct_retained_generation_isolated_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers directory->local edit, mid-run B->C checkout switch, and separate isolated dirs per retained generation."""
    from agent_worktrees import _promoted_payload

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(pfo, "_ensure_git_ignored", lambda _checkout: None)

    footprint_a = _make_promoted_footprint(
        tmp_path / "fp-a",
        plugins={"agent-dispatch": {"version": "0.28.1-dev1", "runtimeScope": "universal"}},
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "fp-b",
        plugins={"agent-dispatch": {"version": "0.28.2-dev1", "runtimeScope": "universal"}},
    )
    footprint_c = _make_promoted_footprint(
        tmp_path / "fp-c",
        plugins={"agent-dispatch": {"version": "0.28.3-dev1", "runtimeScope": "universal"}},
    )

    # 1. Ledger-stamped B entry whose source kind is edited from "directory" -> "local", then machine switches to A:
    #    both acquisition and planning preserve B (do NOT mistake edited "local" entry for ledger-owned).
    _write_override_file(home, footprint_b)
    edited_repo = tmp_path / "edited-repo"
    (edited_repo / ".git" / "info").mkdir(parents=True)
    with promoted_marketplace_scope(home=home, copilot_home=copilot_home) as ov_b:
        assert ov_b is not None
        pfo.sync_checkout_overlay(edited_repo, override=ov_b, ensure_trust=False)
    _write_json(
        edited_repo / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "local", "path": (footprint_b / "marketplace").as_posix()}
                }
            }
        },
    )
    _write_override_file(home, footprint_a)
    step_edited = update_runtime_plan.plan_registered(
        "agent-dispatch", "linux", force=False, gate_context=edited_repo
    )
    assert step_edited.payload == (footprint_b / "marketplace" / "plugins" / "agent-dispatch").resolve()
    assert step_edited.target_version == "0.28.2-dev1"

    # 2. Invocation checkout switches B -> C mid-run after dispatch_update opens scope:
    #    acquisition, engine lookup, and planning ALL stay on leased B!
    switch_repo = tmp_path / "switch-repo"
    (switch_repo / ".git" / "info").mkdir(parents=True)
    _write_json(
        switch_repo / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": (footprint_b / "marketplace").as_posix()}
                }
            }
        },
    )
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: switch_repo)

    def _standalone_switch() -> int:
        # Mutate switch_repo from B -> C after dispatch_update already leased B.
        _write_json(
            switch_repo / ".github" / "copilot" / "settings.local.json",
            {
                "extraKnownMarketplaces": {
                    "copilot-extensions": {
                        "source": {"source": "directory", "path": (footprint_c / "marketplace").as_posix()}
                    }
                }
            },
        )
        with pfo.promoted_acquisition_contexts([switch_repo], fallback_resolver=lambda: None) as ctx_map:
            acq_dir = ctx_map[switch_repo]
            assert acq_dir is not None and acq_dir != switch_repo
            acq_cfg = json.loads(
                (acq_dir / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")
            )
            assert Path(
                acq_cfg["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
            ).resolve() == (footprint_b / "marketplace").resolve()
        step_after = update_runtime_plan.plan_registered(
            "agent-dispatch", "linux", force=False, gate_context=switch_repo
        )
        assert step_after.payload == (footprint_b / "marketplace" / "plugins" / "agent-dispatch").resolve()
        assert step_after.target_version == "0.28.2-dev1"
        return 0

    rc_sw = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_switch
    )
    assert rc_sw == 0

    # 3. Two repos pinning different retained generations (gen-1 vs gen-2) of the SAME footprint root
    #    requiring isolated fallback directories must receive DISTINCT isolated dirs without overwriting each other!
    gen_root = tmp_path / "multi-gen"
    _make_promoted_footprint(
        gen_root,
        plugins={"agent-dispatch": {"version": "0.28.1-dev1", "runtimeScope": "universal"}},
        marketplace_rel="generations/gen-1/marketplace",
    )
    _make_promoted_footprint(
        gen_root,
        plugins={"agent-dispatch": {"version": "0.28.2-dev1", "runtimeScope": "universal"}},
        marketplace_rel="generations/gen-2/marketplace",
    )
    _write_override_file(home, footprint_a)
    repo_g1 = tmp_path / "repo-g1"
    repo_g2 = tmp_path / "repo-g2"
    (repo_g1 / ".git" / "info").mkdir(parents=True)
    (repo_g2 / ".git" / "info").mkdir(parents=True)
    _write_json(
        repo_g1 / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (gen_root / "generations" / "gen-1" / "marketplace").as_posix(),
                    }
                }
            }
        },
    )
    _write_json(
        repo_g2 / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (gen_root / "generations" / "gen-2" / "marketplace").as_posix(),
                    }
                }
            }
        },
    )
    from plugin_resolve import read_repo_settings as orig_read

    read_count = 0

    def _fail_after_lease(repo_dir: Path) -> object:
        nonlocal read_count
        read_count += 1
        if read_count > 2:
            raise OSError("force isolated fallback")
        return orig_read(repo_dir)

    monkeypatch.setattr(_promoted_payload, "read_repo_settings", _fail_after_lease)
    with pfo.promoted_acquisition_contexts([repo_g1, repo_g2], fallback_resolver=lambda: None) as ctx_map:
        iso1 = ctx_map[repo_g1]
        iso2 = ctx_map[repo_g2]
        assert iso1 is not None and iso2 is not None and iso1 != iso2
        p1 = Path(
            json.loads((iso1 / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8"))[
                "extraKnownMarketplaces"
            ]["copilot-extensions"]["source"]["path"]
        ).resolve()
        p2 = Path(
            json.loads((iso2 / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8"))[
                "extraKnownMarketplaces"
            ]["copilot-extensions"]["source"]["path"]
        ).resolve()
        assert p1 == (gen_root / "generations" / "gen-1" / "marketplace").resolve()
        assert p2 == (gen_root / "generations" / "gen-2" / "marketplace").resolve()
    monkeypatch.setattr(_promoted_payload, "read_repo_settings", orig_read)

    # 4. Flat active <root>/marketplace with a same-root operator "local" pin to retained generations/gen-1/marketplace:
    #    must NOT classify the "local" pin as healable; planning preserves gen-1!
    flat_root = tmp_path / "flat-root"
    _make_promoted_footprint(
        flat_root,
        plugins={"agent-dispatch": {"version": "0.28.1-dev1", "runtimeScope": "universal"}},
        marketplace_rel="generations/gen-1/marketplace",
    )
    _make_promoted_footprint(
        flat_root,
        plugins={"agent-dispatch": {"version": "0.28.9-dev1", "runtimeScope": "universal"}},
        marketplace_rel="marketplace",
    )
    _write_override_file(home, flat_root)
    local_gen1_repo = tmp_path / "local-gen1-repo"
    (local_gen1_repo / ".git" / "info").mkdir(parents=True)
    _write_json(
        local_gen1_repo / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "local",
                        "path": (flat_root / "generations" / "gen-1" / "marketplace").as_posix(),
                    }
                }
            }
        },
    )
    step_local_gen1 = update_runtime_plan.plan_registered(
        "agent-dispatch", "linux", force=False, gate_context=local_gen1_repo
    )
    assert step_local_gen1.payload == (
        flat_root / "generations" / "gen-1" / "marketplace" / "plugins" / "agent-dispatch"
    ).resolve()
    assert step_local_gen1.target_version == "0.28.1-dev1"

    # 5. Mid-run A -> B divergence on a machine-selected checkout:
    #    scope opens on machine footprint A, checkout is edited to operator-owned B pin before acquisition ->
    #    acquisition isolates onto A (preserving operator edit on checkout) and planning stays on A!
    _write_override_file(home, footprint_a)
    diverge_repo = tmp_path / "diverge-a-to-b"
    (diverge_repo / ".git" / "info").mkdir(parents=True)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: diverge_repo)

    def _standalone_a_to_b() -> int:
        _write_json(
            diverge_repo / ".github" / "copilot" / "settings.local.json",
            {
                "extraKnownMarketplaces": {
                    "copilot-extensions": {
                        "source": {"source": "directory", "path": (footprint_b / "marketplace").as_posix()}
                    }
                }
            },
        )
        with pfo.promoted_acquisition_contexts([diverge_repo], fallback_resolver=lambda: None) as ctx_map:
            acq_dir = ctx_map[diverge_repo]
            assert acq_dir is not None and acq_dir != diverge_repo
            acq_cfg = json.loads(
                (acq_dir / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")
            )
            assert Path(
                acq_cfg["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
            ).resolve() == (footprint_a / "marketplace").resolve()
        # Operator's B edit on diverge_repo remains untouched, while planning also stays on leased A!
        repo_cfg = json.loads(
            (diverge_repo / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")
        )
        assert Path(
            repo_cfg["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
        ).resolve() == (footprint_b / "marketplace").resolve()
        step_a = update_runtime_plan.plan_registered(
            "agent-dispatch", "linux", force=False, gate_context=diverge_repo
        )
        assert step_a.payload == (footprint_a / "marketplace" / "plugins" / "agent-dispatch").resolve()
        assert step_a.target_version == "0.28.1-dev1"
        return 0

    rc_ab_div = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_a_to_b
    )
    assert rc_ab_div == 0

    # 6. Non-default marketplace_dir (e.g. <B>/payloads): still detects promoted root B,
    #    acquires B's read lease, and enforces B's interrupted-publication marker!
    custom_b = _make_promoted_footprint(
        tmp_path / "custom-mp-b",
        plugins={"agent-dispatch": {"version": "0.28.7-dev1", "runtimeScope": "universal"}},
        marketplace_rel="payloads",
    )
    repo_custom_b = tmp_path / "repo-custom-b"
    (repo_custom_b / ".git" / "info").mkdir(parents=True)
    _write_json(
        repo_custom_b / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": (custom_b / "payloads").as_posix()}
                }
            }
        },
    )
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: repo_custom_b)
    custom_b_locked: list[bool] = []

    def _standalone_custom_b() -> int:
        custom_b_locked.append(_rw_lock_free(custom_b))
        step = update_runtime_plan.plan_registered(
            "agent-dispatch", "linux", force=False, gate_context=repo_custom_b
        )
        assert step.payload == (custom_b / "payloads" / "plugins" / "agent-dispatch").resolve()
        assert step.target_version == "0.28.7-dev1"
        return 0

    rc_custom = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone_custom_b
    )
    assert rc_custom == 0
    assert custom_b_locked == [False]
    assert _rw_lock_free(custom_b) is True

    # Interrupted-publication marker on custom_b root fails closed!
    (custom_b / ".local-promotion-in-progress.json").write_text("{}", encoding="utf-8")
    rc_interrupted = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, lambda: 0
    )
    assert rc_interrupted == 1


def test_plan_engine_skips_current_when_promoted_source_commit_and_assembly_hash_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After engine_repair installs a source-qualified promoted slot, plan_engine skips only on exact commit+hash match."""
    import shutil

    repo_root = Path(__file__).resolve().parents[3]
    real_scripts = repo_root / "plugins" / "agent-worktrees" / "scripts"
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(reconcile, "hook_shims_drifted", lambda *_a, **_kw: False)

    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={"agent-worktrees": {"version": "1.47.8-dev1", "runtimeScope": "universal"}},
    )
    aw_promoted = footprint / "marketplace" / "plugins" / "agent-worktrees"
    (aw_promoted / "pyproject.toml").write_text(
        '[project]\nname = "agent-worktrees"\nversion = "1.47.8-dev1"\n', encoding="utf-8"
    )
    src_mod = aw_promoted / "src" / "agent_worktrees" / "__init__.py"
    src_mod.parent.mkdir(parents=True, exist_ok=True)
    src_mod.write_text('__version__ = "1.47.8-dev1"\n', encoding="utf-8")
    for src_script in real_scripts.glob("versioned_runtime*.py"):
        if src_script.is_file():
            shutil.copy2(src_script, aw_promoted / "scripts" / src_script.name)
    _write_override_file(home, footprint)

    # Compute exact assembly_hash using versioned_runtime_source directly.
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_test_vrs", aw_promoted / "scripts" / "versioned_runtime_source.py"
    )
    assert spec is not None and spec.loader is not None
    vrs = importlib.util.module_from_spec(spec)
    sys.modules["_test_vrs"] = vrs
    sys.path.insert(0, str(aw_promoted / "scripts"))
    try:
        spec.loader.exec_module(vrs)
        digest = str(vrs.assembly_hash(aw_promoted))
        rt_ver = str(vrs.runtime_version("1.47.8-dev1", "a" * 40, digest))
    finally:
        sys.modules.pop("_test_vrs", None)
        sys.path.remove(str(aw_promoted / "scripts"))

    # Create a complete deployed ~/.agent-worktrees slot matching rt_ver (as written by engine_repair).
    rt_root = home / ".agent-worktrees"
    slot_dir = rt_root / "versions" / rt_ver
    py_bin = slot_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    py_bin.parent.mkdir(parents=True, exist_ok=True)
    py_bin.write_text("", encoding="utf-8")
    _write_json(
        slot_dir / ".install-complete.json",
        {"version": rt_ver, "completed_at": "2026-12-16T00:00:00Z", "pid": os.getpid()},
    )
    (rt_root / "current-version").write_text(rt_ver + "\n", encoding="utf-8")
    _write_json(
        rt_root / "deploy-manifest.json",
        {
            "schema_version": 3,
            "service": "agent-worktrees",
            "source": {"kind": "marketplace", "version": "1.47.8-dev1"},
            "venv": str(slot_dir),
            "runtime_version": rt_ver,
            "runtime_source": {
                "schema": "copilot-extensions.runtime-source",
                "version": 1,
                "plugin": "agent-worktrees",
                "package_version": "1.47.8-dev1",
                "source_commit": "a" * 40,
                "source_tree": "b" * 40,
                "assembly_hash": digest,
                "runtime_version": rt_ver,
            },
        },
    )

    with promoted_marketplace_scope(home=home, copilot_home=copilot_home):
        step_match = update_runtime_plan.plan_engine(aw_promoted, "linux", force=False)
        assert step_match.status == "SKIPPED (current)"

        # Repaired slot (<base>.repair.<32hex>) with matching commit + assembly_hash is ALSO accepted as current!
        repaired_ver = f"{rt_ver}.repair.{'f' * 32}"
        repaired_slot = rt_root / "versions" / repaired_ver
        rep_py = repaired_slot / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        rep_py.parent.mkdir(parents=True, exist_ok=True)
        rep_py.write_text("", encoding="utf-8")
        _write_json(
            repaired_slot / ".install-complete.json",
            {"version": repaired_ver, "completed_at": "2026-12-16T00:00:00Z", "pid": os.getpid()},
        )
        (rt_root / "current-version").write_text(repaired_ver + "\n", encoding="utf-8")
        _write_json(
            rt_root / "deploy-manifest.json",
            {
                "schema_version": 3,
                "service": "agent-worktrees",
                "source": {"kind": "marketplace", "version": "1.47.8-dev1"},
                "venv": str(repaired_slot),
                "runtime_version": repaired_ver,
                "runtime_source": {
                    "schema": "copilot-extensions.runtime-source",
                    "version": 1,
                    "plugin": "agent-worktrees",
                    "package_version": "1.47.8-dev1",
                    "source_commit": "a" * 40,
                    "source_tree": "b" * 40,
                    "assembly_hash": digest,
                    "runtime_version": rt_ver,
                },
            },
        )
        step_repaired = update_runtime_plan.plan_engine(aw_promoted, "linux", force=False)
        assert step_repaired.status == "SKIPPED (current)"

        # Tampered/corrupt receipt (current commit+digest, but runtime_version names an older commit) MUST NOT skip!
        older_ver = f"1.47.8-dev1+source.{'0' * 40}.{digest[:16]}"
        older_slot = rt_root / "versions" / older_ver
        old_py = older_slot / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        old_py.parent.mkdir(parents=True, exist_ok=True)
        old_py.write_text("", encoding="utf-8")
        _write_json(
            older_slot / ".install-complete.json",
            {"version": older_ver, "completed_at": "2026-12-16T00:00:00Z", "pid": os.getpid()},
        )
        (rt_root / "current-version").write_text(older_ver + "\n", encoding="utf-8")
        _write_json(
            rt_root / "deploy-manifest.json",
            {
                "schema_version": 3,
                "service": "agent-worktrees",
                "source": {"kind": "marketplace", "version": "1.47.8-dev1"},
                "venv": str(older_slot),
                "runtime_version": older_ver,
                "runtime_source": {
                    "schema": "copilot-extensions.runtime-source",
                    "version": 1,
                    "plugin": "agent-worktrees",
                    "package_version": "1.47.8-dev1",
                    "source_commit": "a" * 40,
                    "source_tree": "b" * 40,
                    "assembly_hash": digest,
                    "runtime_version": older_ver,
                },
            },
        )
        step_tampered = update_runtime_plan.plan_engine(aw_promoted, "linux", force=False)
        assert step_tampered.status == ""
        assert step_tampered.argv

        # Restore the valid baseline so subsequent byte-change and commit-advance checks test real invalidation!
        (rt_root / "current-version").write_text(rt_ver + "\n", encoding="utf-8")
        _write_json(
            rt_root / "deploy-manifest.json",
            {
                "schema_version": 3,
                "service": "agent-worktrees",
                "source": {"kind": "marketplace", "version": "1.47.8-dev1"},
                "venv": str(slot_dir),
                "runtime_version": rt_ver,
                "runtime_source": {
                    "schema": "copilot-extensions.runtime-source",
                    "version": 1,
                    "plugin": "agent-worktrees",
                    "package_version": "1.47.8-dev1",
                    "source_commit": "a" * 40,
                    "source_tree": "b" * 40,
                    "assembly_hash": digest,
                    "runtime_version": rt_ver,
                },
            },
        )
        assert update_runtime_plan.plan_engine(aw_promoted, "linux", force=False).status == "SKIPPED (current)"

    # Mutate payload bytes between scopes (simulating a new promotion after lease release, same commit & version,
    # different assembly_hash) -> must NOT skip, and must stage source-qualified inputs without mutating promoted payload!
    src_mod.write_text('__version__ = "1.47.8-dev1"\nCHANGED = True\n', encoding="utf-8")
    with promoted_marketplace_scope(home=home, copilot_home=copilot_home):
        step_changed = update_runtime_plan.plan_engine(aw_promoted, "linux", force=False)
        assert step_changed.status == ""
        assert step_changed.argv
        assert step_changed.artifact != aw_promoted
        assert (step_changed.artifact / "runtime-source.json").is_file()
        assert not (aw_promoted / "runtime-source.json").exists()
        pin_raw = step_changed.environment.get("COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN")
        assert isinstance(pin_raw, str)
        pin_doc = json.loads(pin_raw)
        assert pin_doc["runtime_source"]["source_commit"] == "a" * 40
        assert pin_doc["runtime_source"]["assembly_hash"] != digest

    # Restore bytes, advance promoted footprint source_commit -> must NOT skip!
    src_mod.write_text('__version__ = "1.47.8-dev1"\n', encoding="utf-8")

    _write_json(
        footprint / "promoted-footprint.json",
        {
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "c" * 40,
            "source_tree": "b" * 40,
            "marketplace_dir": "marketplace",
        },
    )
    with promoted_marketplace_scope(home=home, copilot_home=copilot_home):
        step_new_commit = update_runtime_plan.plan_engine(aw_promoted, "linux", force=False)
        assert step_new_commit.status == ""
        assert step_new_commit.argv
        pin_c = json.loads(step_new_commit.environment["COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN"])
        assert pin_c["runtime_source"]["source_commit"] == "c" * 40


def test_promoted_legacy_installers_wrap_command_binding_with_incumbent_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Promoted legacy installers wrap argv with recorded owner and ignore checkout-local bash."""
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    _make_stale_installed_plugins(
        copilot_home,
        {"agent-worktrees": "1.47.4-dev1", "agent-mcp": "0.4.26-dev1"},
    )
    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={
            "agent-worktrees": {"version": "1.47.8-dev1", "runtimeScope": "universal"},
            "agent-mcp": {"version": "0.4.28-dev1", "runtimeScope": "universal"},
        },
    )
    for name in ("agent-worktrees", "agent-mcp"):
        cb = footprint / "marketplace" / "plugins" / name / "scripts" / "command_binding.py"
        cb.write_text("# stub command_binding\n", encoding="utf-8")
    _write_override_file(home, footprint)

    incumbent_aw = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    incumbent_mcp = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-mcp"
    promoted_aw = (footprint / "marketplace" / "plugins" / "agent-worktrees").resolve()
    promoted_mcp = (footprint / "marketplace" / "plugins" / "agent-mcp").resolve()

    # Place a decoy ./bash file in cwd to verify _apply_promoted_command_binding uses shutil.which("bash")!
    decoy_cwd = tmp_path / "decoy-checkout"
    decoy_cwd.mkdir()
    decoy_bash = decoy_cwd / "bash"
    decoy_bash.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    decoy_bash.chmod(0o755)
    monkeypatch.chdir(decoy_cwd)

    with promoted_marketplace_scope(home=home, copilot_home=copilot_home):
        eng = update_runtime_plan.plan_engine(promoted_aw, "linux", force=True)
        assert eng.status == ""
        assert str(promoted_aw / "scripts" / "command_binding.py") in eng.argv
        assert "--source-payload-root" in eng.argv
        assert eng.argv[eng.argv.index("--source-payload-root") + 1] == str(incumbent_aw)
        assert "--run-lifecycle" in eng.argv
        wrapped_shell = eng.argv[eng.argv.index("--") + 1]
        assert Path(wrapped_shell).resolve() != decoy_bash.resolve()
        assert eng.environment.get("COPILOT_PLUGIN_STAGED_FROM") == str(incumbent_aw.resolve())

        reg = update_runtime_plan.plan_registered("agent-mcp", "linux", force=True)
        assert reg.status == ""
        assert str(promoted_mcp / "scripts" / "command_binding.py") in reg.argv
        assert reg.argv[reg.argv.index("--source-payload-root") + 1] == str(incumbent_mcp)
        assert reg.environment.get("COPILOT_PLUGIN_STAGED_FROM") == str(incumbent_mcp.resolve())

        # If deploy-manifest.json is already bound directly to promoted generation A and override switches to B,
        # preserve A as the recorded command owner (do NOT fall through to stale installed-plugins)!
        gen_a_mcp = tmp_path / "promoted-gen-a" / "marketplace" / "plugins" / "agent-mcp"
        gen_a_mcp.mkdir(parents=True)
        _write_json(
            home / ".agent-mcp" / "deploy-manifest.json",
            {
                "schema_version": 3,
                "service": "agent-mcp",
                "commandBinding": {"payloadRoot": str(gen_a_mcp)},
            },
        )
        reg_gen_switch = update_runtime_plan.plan_registered("agent-mcp", "linux", force=True)
        assert reg_gen_switch.status == ""
        assert reg_gen_switch.argv[reg_gen_switch.argv.index("--source-payload-root") + 1] == str(gen_a_mcp)
        assert reg_gen_switch.environment.get("COPILOT_PLUGIN_STAGED_FROM") == str(gen_a_mcp.resolve())

        # If deploy-manifest.json is already bound directly to the current promoted payload (without staging), do NOT wrap!
        _write_json(
            home / ".agent-mcp" / "deploy-manifest.json",
            {
                "schema_version": 3,
                "service": "agent-mcp",
                "commandBinding": {"payloadRoot": str(promoted_mcp)},
            },
        )
        reg_direct = update_runtime_plan.plan_registered("agent-mcp", "linux", force=True)
        assert reg_direct.status == ""
        assert str(promoted_mcp / "scripts" / "command_binding.py") not in reg_direct.argv
        assert "COPILOT_PLUGIN_STAGED_FROM" not in reg_direct.environment

    # Standalone plan_registered (NO enclosing promoted_marketplace_scope) with source-capable payload:
    # 1) Staged installer + working directory survive plan_registered() returning!
    # 2) Directly-bound promoted payload preserves the original promoted directory as --source-payload-root!
    import shutil
    import subprocess

    repo_root = Path(__file__).resolve().parents[3]
    real_scripts = repo_root / "plugins" / "agent-worktrees" / "scripts"
    (promoted_mcp / "pyproject.toml").write_text(
        '[project]\nname = "agent-mcp"\nversion = "0.4.28-dev1"\n', encoding="utf-8"
    )
    mcp_src = promoted_mcp / "src" / "agent_mcp" / "__init__.py"
    mcp_src.parent.mkdir(parents=True, exist_ok=True)
    mcp_src.write_text('__version__ = "0.4.28-dev1"\n', encoding="utf-8")
    for src_script in real_scripts.glob("versioned_runtime*.py"):
        if src_script.is_file():
            shutil.copy2(src_script, promoted_mcp / "scripts" / src_script.name)

    standalone_step = update_runtime_plan.plan_registered("agent-mcp", "linux", force=True)
    assert standalone_step.status == ""
    assert standalone_step.artifact != promoted_mcp
    assert standalone_step.artifact.is_dir()
    assert (standalone_step.artifact / "runtime-source.json").is_file()
    assert standalone_step.argv[standalone_step.argv.index("--source-payload-root") + 1] == str(promoted_mcp)
    assert standalone_step.environment.get("COPILOT_PLUGIN_STAGED_FROM") == str(promoted_mcp.resolve())

    # 3) Staging timeout (subprocess.TimeoutExpired) produces a blocked step rather than escaping!
    from agent_worktrees import _promoted_payload

    monkeypatch.setattr(
        _promoted_payload,
        "stage_promoted_source_payload",
        lambda *_a, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(["python"], 30)),
    )
    timed_out_step = update_runtime_plan.plan_registered("agent-mcp", "linux", force=True)
    assert timed_out_step.blocked is True
    assert timed_out_step.argv == ()

    # 4) Pipeline-promoted checkout (source_commit present, NO promoted-footprint.json / source_tree):
    #    active_promoted_commit() returns "" so healthy plain-version runtimes stay current!
    from plugin_resolve import PromotedMarketplaceOverride

    pipeline_override = PromotedMarketplaceOverride(
        footprint_root=tmp_path / "pipeline-checkout",
        generation_root=tmp_path / "pipeline-checkout",
        marketplace_dir=tmp_path / "pipeline-checkout",
        source_commit="d" * 40,
        generation_dir=None,
        plugins={"agent-mcp": promoted_mcp},
    )
    (tmp_path / "pipeline-checkout").mkdir(parents=True, exist_ok=True)
    token = _promoted_payload._ACTIVE_SCOPE.set(
        _promoted_payload._ScopeEntry(
            key=_promoted_payload._current_scope_key(home=home, copilot_home=copilot_home),
            active=True,
            override=pipeline_override,
            machine_override=pipeline_override,
            global_override=pipeline_override,
        )
    )
    try:
        assert _promoted_payload.active_promoted_commit("agent-mcp", promoted_mcp) == ""
    finally:
        _promoted_payload._ACTIVE_SCOPE.reset(token)


def test_promoted_agent_containers_sets_source_target_and_validates_before_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Promoted legacy agent-containers sets COPILOT_EXTENSIONS_RUNTIME_SOURCE_TARGET and rechecks before exec."""
    import shutil

    repo_root = Path(__file__).resolve().parents[3]
    real_scripts = repo_root / "plugins" / "agent-worktrees" / "scripts"
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint = _make_promoted_footprint(
        tmp_path / "promoted-containers",
        plugins={"agent-containers": {"version": "0.12.0-dev1", "runtimeScope": "universal"}},
    )
    c_promoted = footprint / "marketplace" / "plugins" / "agent-containers"
    (c_promoted / "pyproject.toml").write_text(
        '[project]\nname = "agent-containers"\nversion = "0.12.0-dev1"\n', encoding="utf-8"
    )
    c_src = c_promoted / "src" / "agent_containers" / "__init__.py"
    c_src.parent.mkdir(parents=True, exist_ok=True)
    c_src.write_text('__version__ = "0.12.0-dev1"\n', encoding="utf-8")
    for src_script in real_scripts.glob("versioned_runtime*.py"):
        if src_script.is_file():
            shutil.copy2(src_script, c_promoted / "scripts" / src_script.name)
    _write_json(
        c_promoted / "runtime-source-target.json",
        {
            "schema": "copilot-extensions.runtime-source-target-provider",
            "version": 1,
            "planner": "scripts/runtime_profile.py",
        },
    )
    profile_state = tmp_path / "profile-state.txt"
    profile_state.write_text("base", encoding="utf-8")
    (c_promoted / "scripts" / "runtime_profile.py").write_text(
        f"""
import argparse, json, sys
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("--plan-source", action="store_true")
p.add_argument("--root", required=True)
p.add_argument("--payload", required=True)
p.add_argument("--expected-source-version", required=True)
p.add_argument("--expected-source-identity", required=True)
a = p.parse_args()
prof = Path({str(profile_state)!r}).read_text(encoding="utf-8").strip()
doc = {{
    "schema": "copilot-extensions.runtime-source-target",
    "version": 1,
    "plugin": "agent-containers",
    "runtime_root": a.root,
    "source": json.loads(a.expected_source_identity),
    "profile": prof,
    "runtime_version": a.expected_source_version + ".profile." + ("1" * 16 if prof == "base" else "2" * 16),
}}
print(json.dumps(doc, sort_keys=True))
""",
        encoding="utf-8",
    )
    _write_override_file(home, footprint)

    with promoted_marketplace_scope(home=home, copilot_home=copilot_home):
        step = update_runtime_plan.plan_registered("agent-containers", "linux", force=True)
        assert step.status == ""
        assert step.source_target is not None
        assert step.source_target.profile == "base"
        assert step.environment.get("COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN")
        assert step.environment.get("COPILOT_EXTENSIONS_RUNTIME_SOURCE_TARGET") == step.source_target.document

        # If profile drifts between planning and execution, _execute_runtime_installer_step refuses before exec!
        profile_state.write_text("full", encoding="utf-8")
        ran = False

        def _should_not_run(*_a: object, **_kw: object) -> object:
            nonlocal ran
            ran = True
            return object()

        monkeypatch.setattr(update_runtime, "_run_human_installer", _should_not_run)
        status = update_runtime._execute_runtime_installer_step(step)
        assert "Source target changed" in status
        assert ran is False


def test_update_integration_preserves_incumbent_legacy_binstub_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Promoted-override legacy update integration keeps incumbent installed-plugins binstub ownership."""
    from agent_worktrees import installer, manager_recovery, update_integration

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    seen_install_dir_contexts: list[str | None] = []

    def _fake_install_dir() -> Path:
        seen_install_dir_contexts.append(os.environ.get("COPILOT_EXTENSIONS_CONTEXT"))
        return home / ".agent-worktrees"

    monkeypatch.setattr(installer, "install_dir", _fake_install_dir)

    _make_stale_installed_plugins(copilot_home, {"agent-worktrees": "1.47.6-dev1"})
    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={"agent-worktrees": {"version": "1.47.11-dev1", "runtimeScope": "universal"}},
    )
    promoted_aw = (footprint / "marketplace" / "plugins" / "agent-worktrees").resolve()
    (promoted_aw / "scripts" / "command_binding.py").write_text("# stub\n", encoding="utf-8")
    incumbent_aw = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    _write_json(
        home / ".agent-worktrees" / "deploy-manifest.json",
        {
            "schema_version": 3,
            "service": "agent-worktrees",
            "commandBinding": {"payloadRoot": str(incumbent_aw)},
        },
    )
    _write_override_file(home, footprint)

    seen_roots: list[str | None] = []

    def _fake_reconcile() -> dict[str, object]:
        seen_roots.append(os.environ.get("AGENT_WORKTREES_PAYLOAD_ROOT"))
        return {"registered": ["demo"], "blocked": [], "preserved": []}

    monkeypatch.setattr(manager_recovery, "recover", lambda: {"status": "not-adopted"})
    monkeypatch.setattr(installer, "reconcile_binstubs", _fake_reconcile)
    monkeypatch.setattr(
        pfo, "refresh_managed_overlays", lambda: {"errors": [], "refreshed": []},
    )

    with promoted_marketplace_scope(home=home, copilot_home=copilot_home):
        # Legacy scope preserves incumbent installed-plugins owner for binstub receipts
        # even when the caller process has an inherited COPILOT_EXTENSIONS_CONTEXT.
        monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "inherited-cell-context")
        assert update_integration._binstub_payload(promoted_aw, {}) == incumbent_aw
        assert seen_install_dir_contexts == [None]
        monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
        # Namespaced cell scope retains the selected promoted payload.
        assert (
            update_integration._binstub_payload(
                promoted_aw, {"COPILOT_EXTENSIONS_CONTEXT": "cell-ctx"}
            )
            == promoted_aw
        )
        ok = update_integration.finish(promoted_aw, "linux", {})
        assert ok is True
        assert seen_roots == [str(incumbent_aw)]


@pytest.mark.parametrize(
    ("plugin", "script_name", "expected_helper", "expected_source"),
    [
        ("agent-mcp", "init.sh", '"$PLUGIN_DIR/scripts/command_binding.py"', '--payload-root "$PLUGIN_DIR" --source-payload-root "$SOURCE_MANIFEST_PATH"'),
        ("agent-mcp", "init.ps1", "(Join-Path $PluginDir 'scripts/command_binding.py')", "'--payload-root', $PluginDir, '--source-payload-root', $sourceManifestPath"),
        ("agent-machines", "init.sh", '"$PLUGIN_DIR/scripts/command_binding.py"', '--payload-root "$PLUGIN_DIR" --source-payload-root "$SOURCE_PLUGIN_DIR"'),
        ("agent-machines", "init.ps1", "(Join-Path $PluginDir 'scripts/command_binding.py')", "'--payload-root', $PluginDir, '--source-payload-root', $sourcePluginDir"),
        ("agent-ssh", "install.sh", '"$PLUGIN_DIR/scripts/command_binding.py"', '--payload-root "$PLUGIN_DIR" --source-payload-root "$SOURCE_PATH"'),
        ("agent-ssh", "install.ps1", "(Join-Path $PluginDir 'scripts/command_binding.py')", "'--payload-root', $PluginDir, '--source-payload-root', $sourcePath"),
    ],
)
def test_source_manifest_publication_uses_current_payload_binding_helper(
    plugin: str, script_name: str, expected_helper: str, expected_source: str,
) -> None:
    """Source-pinned legacy installers must load command_binding.py from $PLUGIN_DIR, not a stale incumbent."""
    repo_root = Path(__file__).resolve().parents[3]
    text = (repo_root / "plugins" / plugin / "scripts" / script_name).read_text(encoding="utf-8")
    assert expected_helper in text
    assert expected_source in text


def test_same_lineage_admits_leased_promoted_override_when_incumbent_dir_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers real end-to-end legacy -> footprint A -> (A removed) -> footprint B binstub
    migration, rejects unrelated local owners, and rejects repository-selected ordinary
    directory marketplaces (no lease / empty source_commit)."""
    import shutil

    from agent_worktrees import installer, project_command_migration as pcm

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(installer, "install_dir", lambda: home / ".agent-worktrees")
    monkeypatch.setattr(installer, "local_bin", lambda: home / ".local" / "bin")
    monkeypatch.setattr(installer, "read_projects_registry", lambda: {"projects": {"demo": {}}})
    monkeypatch.setattr(
        installer,
        "_project_identity",
        lambda project, repo_dir=None: {
            "name": project,
            "path": str(tmp_path / "proj"),
            "remote": "https://example.invalid/proj.git",
        },
    )

    repo_url = "https://github.com/ThomasMichon/copilot-extensions"
    incumbent_aw = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    _write_json(
        incumbent_aw / "plugin.json",
        {
            "name": "agent-worktrees",
            "version": "1.48.1-dev1",
            "repository": repo_url,
            "runtimeScope": "universal",
        },
    )
    footprint_a = _make_promoted_footprint(
        tmp_path / "promoted-a",
        plugins={
            "agent-worktrees": {
                "version": "1.48.2-dev1",
                "repository": repo_url,
                "runtimeScope": "universal",
            }
        },
    )
    promoted_a = (footprint_a / "marketplace" / "plugins" / "agent-worktrees").resolve()
    footprint_b = _make_promoted_footprint(
        tmp_path / "promoted-b",
        plugins={
            "agent-worktrees": {
                "version": "1.48.3-dev1",
                "repository": repo_url,
                "runtimeScope": "universal",
            }
        },
    )
    promoted_b = (footprint_b / "marketplace" / "plugins" / "agent-worktrees").resolve()
    _write_override_file(home, footprint_a)

    # 1. Deploy initial binstub & receipt from legacy installed-plugins, then remove incumbent dir.
    monkeypatch.setenv("AGENT_WORKTREES_PAYLOAD_ROOT", str(incumbent_aw))
    installer._deploy_project_binstub("demo")
    legacy_receipt = installer._read_receipt("demo")
    assert legacy_receipt is not None
    assert legacy_receipt["owner"]["marketplace"] == "copilot-extensions"
    shutil.rmtree(incumbent_aw)
    assert not incumbent_aw.exists()

    # 2. Fails closed outside an active leased promoted-marketplace scope.
    monkeypatch.setenv("AGENT_WORKTREES_PAYLOAD_ROOT", str(promoted_a))
    with pytest.raises(installer.BinstubOwnershipError):
        installer._deploy_project_binstub("demo")

    # 3. Legacy -> footprint A persists promoted_override provenance; downgrade/wrong-repo refused.
    with promoted_marketplace_scope(home=home, copilot_home=copilot_home):
        owner_a = installer._binstub_owner()
        assert owner_a["marketplace"] == "local"
        assert owner_a.get("promoted_override") == "1"
        assert pcm.same_lineage(legacy_receipt, owner_a) is True
        assert pcm.same_lineage(legacy_receipt, {**owner_a, "plugin_version": "1.48.0-dev1"}) is False
        assert pcm.same_lineage(legacy_receipt, {**owner_a, "repository": "https://github.com/other/repo"}) is False
        installer._deploy_project_binstub("demo")

    receipt_a = installer._read_receipt("demo")
    assert receipt_a is not None
    assert receipt_a["owner"]["marketplace"] == "local"
    assert receipt_a["owner"].get("promoted_override") == "1"

    # 4. Outside-scope same-owner refresh on A succeeds and preserves promoted_override provenance.
    installer._deploy_project_binstub("demo")
    receipt_a_refreshed = installer._read_receipt("demo")
    assert receipt_a_refreshed is not None
    assert receipt_a_refreshed["owner"].get("promoted_override") == "1"

    # 5. Remove footprint A completely, switch host override to footprint B -> A -> B admitted!
    shutil.rmtree(footprint_a)
    assert not promoted_a.exists()
    _write_override_file(home, footprint_b)
    monkeypatch.setenv("AGENT_WORKTREES_PAYLOAD_ROOT", str(promoted_b))
    with promoted_marketplace_scope(home=home, copilot_home=copilot_home):
        installer._deploy_project_binstub("demo")
        owner_b = installer._binstub_owner()
        assert owner_b.get("promoted_override") == "1"
        # Unrelated local owner (no promoted_override) MUST remain refused!
        unrelated_local_receipt = {
            "owner": {
                "marketplace_id": "",
                "install_receipt": "",
                "marketplace": "local",
                "plugin": "agent-worktrees",
                "payload_root": (tmp_path / "unrelated-checkout").as_posix(),
                "repository": repo_url,
                "plugin_version": "1.48.1-dev1",
            },
            "runtime": {"root": str(home / ".agent-worktrees")},
        }
        assert pcm.same_lineage(unrelated_local_receipt, owner_b) is False

    receipt_b = installer._read_receipt("demo")
    assert receipt_b is not None
    assert receipt_b["owner"].get("promoted_override") == "1"
    assert Path(receipt_b["owner"]["payload_root"]).resolve() == promoted_b

    # 6. Repository-selected ordinary directory marketplace (no promoted-footprint.json / empty source_commit)
    #    MUST be rejected even when plugin, repository, and forward version match!
    ordinary_mp = tmp_path / "ordinary-dev-marketplace"
    ordinary_aw = ordinary_mp / "plugins" / "agent-worktrees"
    _write_json(
        ordinary_aw / "plugin.json",
        {
            "name": "agent-worktrees",
            "version": "1.48.9-dev1",
            "repository": repo_url,
            "runtimeScope": "universal",
        },
    )
    _write_json(
        ordinary_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}],
        },
    )
    dev_repo = tmp_path / "ordinary-dev-repo"
    (dev_repo / ".git" / "info").mkdir(parents=True)
    _write_json(
        dev_repo / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": ordinary_mp.as_posix()}
                }
            }
        },
    )
    monkeypatch.setenv("AGENT_WORKTREES_PAYLOAD_ROOT", str(ordinary_aw.resolve()))
    with promoted_marketplace_scope(home=home, copilot_home=copilot_home, repo_dir=dev_repo):
        ordinary_owner = installer._binstub_owner()
        assert "promoted_override" not in ordinary_owner
        assert pcm.same_lineage(legacy_receipt, ordinary_owner) is False
        assert pcm.same_lineage(receipt_b, ordinary_owner) is False
        with pytest.raises(installer.BinstubOwnershipError):
            installer._deploy_project_binstub("demo")


def test_live_main_marketplace_overrides_stale_installed_plugins_when_override_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2613: live directory marketplace (main-marketplace) beats stale installed-plugins on retired runtimes."""
    from agent_worktrees._promoted_payload import (
        effective_core_payload_dir,
        find_installed_worktrees_plugin_dir,
    )

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    main_mp = suite_root / "main-marketplace"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    # worktree-manager update --runtime-sources propagates OVERRIDE_DISABLE_ENV="1" for standing main.
    monkeypatch.setenv(OVERRIDE_DISABLE_ENV, "1")
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    # Stale installed-plugins cache still has runtimeScope="universal" on retired budget-guidance + removed-plugin.
    _make_stale_installed_plugins(
        copilot_home,
        {
            "agent-worktrees": "1.47.0-dev1",
            "budget-guidance": "0.3.23-dev1",
            "retired-plugin": "0.1.0-dev1",
        },
    )
    # Live main-marketplace has budget-guidance 0.3.34-dev1 with NO runtimeScope and no retired-plugin.
    for name, manifest in {
        "agent-worktrees": {"version": "1.50.5-dev1", "runtimeScope": "universal"},
        "budget-guidance": {"version": "0.3.34-dev1"},
    }.items():
        _write_json(main_mp / "plugins" / name / "plugin.json", {"name": name, **manifest})
    _write_json(
        main_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [
                {"name": "agent-worktrees", "source": "./plugins/agent-worktrees"},
                {"name": "budget-guidance", "source": "./plugins/budget-guidance"},
            ],
        },
    )

    worktree = tmp_path / "harness-wt"
    _write_json(
        worktree / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": main_mp.as_posix()}
                }
            }
        },
    )
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: worktree)

    # 1. plan_registered inspects main-marketplace (payload-only, eligible=False), not stale installed-plugins.
    bg_step = update_runtime_plan.plan_registered(
        "budget-guidance", "linux", force=False, gate_context=worktree,
    )
    assert bg_step.eligible is False
    assert bg_step.status == "payload-only"
    assert bg_step.payload == (main_mp / "plugins" / "budget-guidance").resolve()

    # 2. A plugin removed from main-marketplace is skipped non-blockingly without reviving stale cache.
    removed_step = update_runtime_plan.plan_registered(
        "retired-plugin", "linux", force=False, gate_context=worktree,
    )
    assert removed_step.eligible is False
    assert removed_step.required is False
    assert removed_step.blocked is False
    assert removed_step.status == "SKIPPED (not in live marketplace)"
    from agent_worktrees.update_runtime_source import check_source_coverage

    check_source_coverage({}, (bg_step, removed_step))
    assert [s for s in (bg_step, removed_step) if s.required and s.blocked] == []

    # 3. effective_core_payload_dir and find_installed_worktrees_plugin_dir resolve live main-marketplace.
    assert effective_core_payload_dir("budget-guidance", repo_dir=worktree) == (
        main_mp / "plugins" / "budget-guidance"
    ).resolve()
    assert find_installed_worktrees_plugin_dir(
        home=home, copilot_home=copilot_home, marketplace="copilot-extensions",
    ) == (main_mp / "plugins" / "agent-worktrees").resolve()

    # 4. Outside any worktree (gate_context=None, _marketplace_context=None) on install-footprint=new,
    #    Manager-owned ~/.copilot-extensions/main-marketplace still overrides stale installed-plugins.
    (suite_root / "install-footprint").write_text("new\n", encoding="ascii")
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: None)
    bg_global = update_runtime_plan.plan_registered(
        "budget-guidance", "linux", force=False, gate_context=None,
    )
    assert bg_global.eligible is False
    assert bg_global.status == "payload-only"
    assert bg_global.payload == (main_mp / "plugins" / "budget-guidance").resolve()

    # 5. Namespaced cell module under OVERRIDE_DISABLE_ENV="1" keeps its installed cell payload,
    #    not the live main-marketplace sibling payload.
    _make_stale_installed_plugins(copilot_home, {"agent-bridge": "0.22.0-dev1"})
    _write_json(
        main_mp / "plugins" / "agent-bridge" / "plugin.json",
        {"name": "agent-bridge", "version": "0.23.9-dev1", "runtimeScope": "universal"},
    )
    _write_json(
        main_mp / "plugins" / "agent-worktrees" / "modules.json",
        {"modules": [{"name": "agent-bridge", "source": "agent-bridge"}]},
    )
    _write_json(
        main_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [
                {"name": "agent-worktrees", "source": "./plugins/agent-worktrees"},
                {"name": "agent-bridge", "source": "./plugins/agent-bridge"},
                {"name": "budget-guidance", "source": "./plugins/budget-guidance"},
            ],
        },
    )
    monkeypatch.setattr(update_runtime_plan, "_namespaced_cell_active", lambda n: n == "agent-bridge")
    mod_steps = update_runtime_plan.plan_modules(
        main_mp / "plugins" / "agent-worktrees",
        "linux",
        None,
        targets={
            "agent-bridge": update_runtime._RegisteredPluginTarget(
                worktree, update_runtime._PluginActivation.ACTIVE,
            )
        },
    )
    assert len(mod_steps) == 1
    assert mod_steps[0].payload == copilot_home / "installed-plugins" / "copilot-extensions" / "agent-bridge"
    monkeypatch.undo()

    # 6. Catalog-listed broken local or null-source entries block; remote object entry retains installed-plugins.
    _make_stale_installed_plugins(
        copilot_home,
        {"remote-plugin": "0.5.0-dev1", "broken-local": "0.1.0-dev1", "null-source": "0.1.0-dev1"},
    )
    _write_json(
        main_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [
                {"name": "agent-worktrees", "source": "./plugins/agent-worktrees"},
                {"name": "agent-bridge", "source": "./plugins/agent-bridge"},
                {"name": "budget-guidance", "source": "./plugins/budget-guidance"},
                {"name": "broken-local", "source": "./plugins/missing-dir"},
                {"name": "null-source", "source": None},
                {"name": "remote-plugin", "source": {"source": "github", "repo": "example/remote-plugin"}},
            ],
        },
    )
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.setenv(OVERRIDE_DISABLE_ENV, "1")
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: worktree)
    for bad_name in ("broken-local", "null-source"):
        bad_step = update_runtime_plan.plan_registered(
            bad_name, "linux", force=False, gate_context=worktree,
        )
        assert bad_step.required is True and bad_step.blocked is True and bad_step.status == "payload not installed"
    remote_step = update_runtime_plan.plan_registered(
        "remote-plugin", "linux", force=False, gate_context=worktree,
    )
    assert remote_step.payload == copilot_home / "installed-plugins" / "copilot-extensions" / "remote-plugin"

    # 7. Malformed marketplace.json (non-list plugins) blocks instead of treating plugins as removed.
    _write_json(
        main_mp / ".github" / "plugin" / "marketplace.json",
        {"name": "copilot-extensions", "plugins": {"agent-bridge": "./plugins/agent-bridge"}},
    )
    malformed_step = update_runtime_plan.plan_registered(
        "agent-bridge", "linux", force=False, gate_context=worktree,
    )
    assert malformed_step.required is True and malformed_step.blocked is True and malformed_step.status == "payload not installed"

    # 8. Raw-source (.changefiles) Manager-owned main-marketplace is rejected even via settings.local.json.
    (main_mp / ".changefiles").mkdir()
    from agent_worktrees._live_directory_payload import local_checkout_marketplace_plugin_dir

    assert local_checkout_marketplace_plugin_dir("budget-guidance", worktree) == (False, None)



