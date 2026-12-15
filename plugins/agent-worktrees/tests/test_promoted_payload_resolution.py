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
    # Absent plugin under an active override must NOT silently fall back to stale installed-plugins or _direct.
    _make_stale_installed_plugins(copilot_home, {"agent-vault": "0.5.5-dev1"})
    _write_json(
        copilot_home / "installed-plugins" / "_direct" / "agent-vault" / "plugin.json",
        {"name": "agent-vault", "version": "0.5.5-dev1", "runtimeScope": "universal"},
    )
    assert reconcile.core_installed_payload_dir("agent-vault") is None
    assert reconcile.installed_payload_dir("agent-vault") is None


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


def test_promoted_scope_holds_read_lease_blocking_concurrent_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent exclusive promotion lock is blocked until dispatch_update finishes consuming files."""
    import argparse
    import errno
    import sys

    from agent_worktrees import project_update_controller

    if sys.platform == "win32":
        pytest.skip("fcntl flock check is POSIX-specific")
    import fcntl

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={
            "agent-worktrees": {"version": "1.47.2-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.8-dev1", "runtimeScope": "universal"},
        },
    )
    _write_override_file(home, footprint)
    lock_path = footprint.parent / f".{footprint.name}.rw.lock"

    def _can_acquire_exclusive_write_lock() -> bool:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as stream:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN}:
                    return False
                raise
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            return True

    observed_inside: list[bool] = []

    def _standalone() -> int:
        assert reconcile.core_installed_payload_dir("agent-bridge") == (
            footprint / "marketplace" / "plugins" / "agent-bridge"
        ).resolve()
        observed_inside.append(_can_acquire_exclusive_write_lock())
        return 0

    rc = project_update_controller.dispatch_update(
        argparse.Namespace(),
        lambda _a: 0,
        lambda _a: None,
        _standalone,
    )
    assert rc == 0
    assert observed_inside == [False]
    # Once consumption finishes, the read lease is released and promotion can proceed.
    assert _can_acquire_exclusive_write_lock() is True


def test_installation_cell_eligibility_and_runtime_env_preserve_promoted_core_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validated promoted core payloads are eligible and preserve explicit COPILOT_EXTENSIONS_CONTEXT."""
    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={
            "agent-bridge": {"version": "0.22.8-dev1", "runtimeScope": "universal"},
        },
    )
    _write_override_file(home, footprint)
    promoted_bridge = (footprint / "marketplace" / "plugins" / "agent-bridge").resolve()
    foreign_bridge = tmp_path / "foreign" / "agent-bridge"
    _write_json(
        foreign_bridge / "plugin.json",
        {"name": "agent-bridge", "version": "0.22.8-dev1", "runtimeScope": "universal"},
    )

    assert reconcile.installation_cell_eligibility("agent-bridge", promoted_bridge) is True
    assert reconcile.installation_cell_eligibility("agent-bridge", foreign_bridge) is False

    # Preserve explicit COPILOT_EXTENSIONS_CONTEXT and cell runtime root through runtime_installer_environment.
    cell_root = (
        home / ".copilot-extensions" / "marketplaces" / reconcile.CORE_MARKETPLACE_ID
        / "plugins" / "agent-bridge"
    )
    cell_context = cell_root / "install.json"
    cell_context.parent.mkdir(parents=True, exist_ok=True)
    cell_context.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        reconcile, "_explicit_context_target", lambda: (cell_context, "agent-bridge")
    )
    monkeypatch.setattr(
        reconcile, "_installation_context_helper", lambda _n, _d: promoted_bridge / "helper.py"
    )
    monkeypatch.setattr(
        reconcile,
        "_run_installation_mode_helper",
        lambda *_a, **_k: {
            "schema": reconcile._INSTALLATION_RESOLUTION_SCHEMA,
            "version": 1,
            "pluginId": "agent-bridge",
            "marketplaceId": reconcile.CORE_MARKETPLACE_ID,
            "status": "ready",
            "reason": "explicit-context",
            "actualMode": "namespaced",
            "desiredMode": "namespaced",
            "allowMutation": True,
            "runtimeRoot": str(cell_root),
            "context": str(cell_context),
        },
    )

    env, root = reconcile.runtime_installer_environment("agent-bridge", promoted_bridge, home=home)
    assert root == cell_root
    assert env["COPILOT_EXTENSIONS_CONTEXT"] == str(cell_context)


def test_build_plan_and_running_version_lag_validate_promoted_marketplace_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multi-plugin reconcile operations validate the promoted marketplace once, not per plugin."""
    from agent_worktrees import _promoted_payload

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={
            "agent-worktrees": {"version": "1.47.2-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.8-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.7-dev1", "runtimeScope": "universal"},
            "agent-logger": {"version": "0.9.1-dev1", "runtimeScope": "universal"},
        },
    )
    _write_override_file(home, footprint)

    repo = tmp_path / "repo"
    _write_json(
        repo / ".github" / "copilot" / "settings.json",
        {
            "enabledPlugins": {
                "agent-worktrees@copilot-extensions": True,
                "agent-bridge@copilot-extensions": True,
                "agent-dispatch@copilot-extensions": True,
                "agent-logger@copilot-extensions": True,
            }
        },
    )

    import contextlib
    import os
    from collections.abc import Iterator

    from plugin_resolve.promoted_override import resolve_leased_promoted_marketplace_override

    calls = 0

    @contextlib.contextmanager
    def _counting_resolve(*args: object, **kwargs: object) -> Iterator[object]:
        nonlocal calls
        calls += 1
        with resolve_leased_promoted_marketplace_override(*args, **kwargs) as ov:  # type: ignore[arg-type]
            yield ov

    monkeypatch.setattr(
        _promoted_payload, "resolve_leased_promoted_marketplace_override", _counting_resolve
    )

    reconcile.build_plan(repo, machine="test-host", save=False)
    assert calls == 1

    calls = 0
    reconcile.running_version_lag(repo)
    assert calls == 1

    # Cached payload lookups inside an active scope must perform zero os.path.realpath() calls.
    with _promoted_payload.promoted_marketplace_scope(home=home, copilot_home=copilot_home):
        realpath_calls = 0
        real_realpath = os.path.realpath

        def _counting_realpath(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *, strict: bool = False) -> str | bytes:
            nonlocal realpath_calls
            realpath_calls += 1
            return real_realpath(path, strict=strict)

        monkeypatch.setattr(os.path, "realpath", _counting_realpath)
        for pname in ("agent-worktrees", "agent-bridge", "agent-dispatch", "agent-logger"):
            assert reconcile.core_installed_payload_dir(pname) is not None
            assert reconcile.installed_payload_dir(pname) is not None
        assert realpath_calls == 0


def test_selection_change_during_lock_acquisition_rechecks_and_locks_final_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the override switches from footprint A to B while acquiring the lock, B is locked and returned."""
    import contextlib
    from collections.abc import Iterator

    from plugin_resolve import promoted_override as po
    from agent_worktrees import _promoted_payload

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={"agent-bridge": {"version": "0.22.1-dev1", "runtimeScope": "universal"}},
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "footprint-b",
        plugins={"agent-bridge": {"version": "0.22.9-dev1", "runtimeScope": "universal"}},
    )
    _write_override_file(home, footprint_a)

    locked_roots: list[Path] = []
    switched = False
    real_hold = po.hold_promoted_footprint_read_lease

    @contextlib.contextmanager
    def _switching_hold(footprint_root: Path, *, timeout: float = 30.0) -> Iterator[Path]:
        nonlocal switched
        locked_roots.append(footprint_root.resolve())
        with real_hold(footprint_root, timeout=timeout) as lock_file:
            if not switched:
                switched = True
                _write_override_file(home, footprint_b)
            yield lock_file

    monkeypatch.setattr(po, "hold_promoted_footprint_read_lease", _switching_hold)

    with _promoted_payload.promoted_marketplace_scope(home=home, copilot_home=copilot_home):
        bridge_dir = reconcile.core_installed_payload_dir("agent-bridge")
        assert bridge_dir == (footprint_b / "marketplace" / "plugins" / "agent-bridge").resolve()
        assert bridge_dir is not None
        assert reconcile.payload_version(bridge_dir) == "0.22.9-dev1"

    assert locked_roots == [footprint_a.resolve(), footprint_b.resolve()]


def test_repo_external_marketplace_b_overrides_or_refuses_machine_footprint_a(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With machine footprint A and repo marketplace B, resolve B when promoted or refuse mismatch."""
    from agent_worktrees import _promoted_payload

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={"agent-bridge": {"version": "0.22.1-dev1", "runtimeScope": "universal"}},
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "footprint-b",
        plugins={"agent-bridge": {"version": "0.22.9-dev1", "runtimeScope": "universal"}},
    )
    _write_override_file(home, footprint_a)

    # Case 1: repo explicitly selects promoted footprint B's marketplace -> resolves B, not A.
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
    with _promoted_payload.promoted_marketplace_scope(
        home=home, copilot_home=copilot_home, repo_dir=repo_b
    ):
        bridge_dir = reconcile.core_installed_payload_dir("agent-bridge")
        assert bridge_dir == (footprint_b / "marketplace" / "plugins" / "agent-bridge").resolve()
        assert bridge_dir is not None
        assert reconcile.payload_version(bridge_dir) == "0.22.9-dev1"

    # Case 2: repo explicitly selects an unpromoted/non-footprint external local marketplace C -> fails closed.
    raw_c = tmp_path / "raw-marketplace-c"
    (raw_c / ".changefiles").mkdir(parents=True)
    repo_c = tmp_path / "repo-c"
    _write_json(
        repo_c / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": raw_c.as_posix()}
                }
            }
        },
    )
    with pytest.raises(PromotedOverrideError, match="outside active promoted footprint"):
        with _promoted_payload.promoted_marketplace_scope(
            home=home, copilot_home=copilot_home, repo_dir=repo_c
        ):
            pass


def test_apply_holds_one_lease_across_diagnostic_and_execution_and_rejects_payload_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """update_launch_cli._apply keeps the read lease across diagnostic+execution, and run_plan_step rejects A->B switch."""
    import errno
    import sys

    from agent_worktrees import reconcile_deployment, update_launch_cli

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={"agent-bridge": {"version": "0.22.1-dev1", "runtimeScope": "universal"}},
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "footprint-b",
        plugins={"agent-bridge": {"version": "0.22.9-dev1", "runtimeScope": "universal"}},
    )
    _write_override_file(home, footprint_a)

    # 1. If a saved plan targeted footprint A's payload_root but override switched to B before run_plan_step, reject (rc=3).
    _write_override_file(home, footprint_b)
    logs: list[str] = []
    ran_installer = False

    def _forbid_run(*_a: object, **_k: object) -> object:
        nonlocal ran_installer
        ran_installer = True
        raise AssertionError("installer must not run when payload_root no longer matches leased payload")

    monkeypatch.setattr("agent_worktrees.installer_run.run_installer", _forbid_run)
    rc_mismatch = reconcile_deployment.run_plan_step(
        ["bash", str(footprint_a / "marketplace" / "plugins" / "agent-bridge" / "scripts" / "install.sh"), "update"],
        {
            "service": "agent-bridge",
            "phase": "runtime",
            "payload_root": str((footprint_a / "marketplace" / "plugins" / "agent-bridge").resolve()),
            "environment": {},
        },
        logs.append,
    )
    assert rc_mismatch == 3
    assert not ran_installer
    assert any("no longer matches the leased payload" in line for line in logs)

    # 2. update_launch_cli._apply holds ONE read lease continuously across execution_diagnostic and _run_plan_step.
    if sys.platform == "win32":
        return
    import fcntl

    lock_b = footprint_b.parent / f".{footprint_b.name}.rw.lock"

    def _exclusive_lock_free() -> bool:
        with lock_b.open("a+b") as stream:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN}:
                    return False
                raise
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            return True

    observed: list[tuple[str, bool]] = []

    def _fake_diag(upd: dict[str, object], *, staged: bool = False) -> None:
        observed.append(("diagnostic", _exclusive_lock_free()))
        return None

    def _fake_step(
        argv: object, upd: dict[str, object], log_fn: object, *, output_fd: int | None = None
    ) -> int:
        observed.append(("execute", _exclusive_lock_free()))
        return 0

    monkeypatch.setattr(update_launch_cli, "execution_diagnostic", _fake_diag)
    monkeypatch.setattr(reconcile, "_run_plan_step", _fake_step)
    res = update_launch_cli._apply(
        {"service": "agent-bridge", "phase": "runtime", "argv": ["true"]}
    )
    assert res["ok"] is True
    assert observed == [("diagnostic", False), ("execute", False)]
    assert _exclusive_lock_free() is True


def test_ledger_owned_stale_overlay_follows_switched_machine_override_and_generation_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale ledger-owned B->A switch follows machine A even if B is gone; generation layout B is recognized."""
    import shutil

    from agent_worktrees import _promoted_payload
    from agent_worktrees import promoted_footprint_overlay as pfo

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={"agent-bridge": {"version": "0.22.9-dev1", "runtimeScope": "universal"}},
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "footprint-b",
        plugins={"agent-bridge": {"version": "0.22.1-dev1", "runtimeScope": "universal"}},
    )

    # 1. Stamp repo under footprint B (recorded in overlay ownership ledger), then switch machine override to A and delete B.
    repo = tmp_path / "repo"
    (repo / ".git" / "info").mkdir(parents=True)
    _write_override_file(home, footprint_b)
    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(pfo, "_ensure_git_ignored", lambda _checkout: None)
    sync_res = pfo.sync_checkout_overlay(repo, suite_root=suite_root, ensure_trust=False)
    assert sync_res["action"] == "stamped"

    _write_override_file(home, footprint_a)
    shutil.rmtree(footprint_b)

    with _promoted_payload.promoted_marketplace_scope(
        home=home, copilot_home=copilot_home, repo_dir=repo
    ):
        bridge_dir = reconcile.core_installed_payload_dir("agent-bridge")
        assert bridge_dir == (footprint_a / "marketplace" / "plugins" / "agent-bridge").resolve()
        assert bridge_dir is not None
        assert reconcile.payload_version(bridge_dir) == "0.22.9-dev1"

    # 2. External operator-selected generation marketplace (<root>/generations/gen-1/marketplace) resolves cleanly.
    gen_root = tmp_path / "footprint-gen"
    gen_mp = gen_root / "generations" / "gen-1" / "marketplace"
    _write_json(
        gen_mp / "plugins" / "agent-bridge" / "plugin.json",
        {"name": "agent-bridge", "version": "0.22.7-dev1", "runtimeScope": "universal"},
    )
    _write_json(
        gen_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-bridge", "source": "./plugins/agent-bridge"}],
        },
    )
    _write_json(
        gen_root / "promoted-footprint.json",
        {
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "c" * 40,
            "source_tree": "d" * 40,
            "generation_dir": "generations/gen-1",
            "marketplace_dir": "generations/gen-1/marketplace",
        },
    )
    repo_gen = tmp_path / "repo-gen"
    _write_json(
        repo_gen / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {"source": "directory", "path": gen_mp.as_posix()}
                }
            }
        },
    )
    with _promoted_payload.promoted_marketplace_scope(
        home=home, copilot_home=copilot_home, repo_dir=repo_gen
    ):
        bridge_dir = reconcile.core_installed_payload_dir("agent-bridge")
        assert bridge_dir == (gen_mp / "plugins" / "agent-bridge").resolve()
        assert bridge_dir is not None
        assert reconcile.payload_version(bridge_dir) == "0.22.7-dev1"

    # 3. Same-footprint AND external generation-pin mismatches (repo pins gen-1 while footprint selects gen-2) fail closed.
    gen2_mp = gen_root / "generations" / "gen-2" / "marketplace"
    _write_json(
        gen2_mp / "plugins" / "agent-bridge" / "plugin.json",
        {"name": "agent-bridge", "version": "0.22.8-dev1", "runtimeScope": "universal"},
    )
    _write_json(
        gen2_mp / ".github" / "plugin" / "marketplace.json",
        {
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-bridge", "source": "./plugins/agent-bridge"}],
        },
    )
    _write_json(
        gen_root / "promoted-footprint.json",
        {
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": "e" * 40,
            "source_tree": "f" * 40,
            "generation_dir": "generations/gen-2",
            "marketplace_dir": "generations/gen-2/marketplace",
        },
    )
    # External mismatch (machine on footprint_a, repo pins gen_root/gen-1 while gen_root selects gen-2):
    with pytest.raises(PromotedOverrideError, match="does not match resolved promoted marketplace"):
        with _promoted_payload.promoted_marketplace_scope(
            home=home, copilot_home=copilot_home, repo_dir=repo_gen
        ):
            pass
    # Same-footprint mismatch (machine on gen_root selecting gen-2, repo manually pins gen_root/gen-1):
    _write_override_file(home, gen_root)
    with pytest.raises(PromotedOverrideError, match="does not match resolved promoted marketplace"):
        with _promoted_payload.promoted_marketplace_scope(
            home=home, copilot_home=copilot_home, repo_dir=repo_gen
        ):
            pass


def test_installation_updates_inventory_validates_promoted_marketplace_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """update --inventory (installation_updates.inventory) validates the promoted marketplace once."""
    import contextlib
    from collections.abc import Iterator

    from plugin_resolve.promoted_override import resolve_leased_promoted_marketplace_override
    from agent_worktrees import _promoted_payload, installation_updates

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint = _make_promoted_footprint(
        tmp_path / "promoted",
        plugins={
            "agent-worktrees": {"version": "1.47.2-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.8-dev1", "runtimeScope": "universal"},
            "agent-dispatch": {"version": "0.28.7-dev1", "runtimeScope": "universal"},
        },
    )
    _write_override_file(home, footprint)
    monkeypatch.setattr(
        update_runtime,
        "_registered_plugin_targets",
        lambda: {
            "agent-worktrees": update_runtime._RegisteredPluginTarget(
                None, update_runtime._PluginActivation.ACTIVE
            ),
            "agent-bridge": update_runtime._RegisteredPluginTarget(
                None, update_runtime._PluginActivation.ACTIVE
            ),
            "agent-dispatch": update_runtime._RegisteredPluginTarget(
                None, update_runtime._PluginActivation.ACTIVE
            ),
        },
    )

    calls = 0

    @contextlib.contextmanager
    def _counting_resolve(*args: object, **kwargs: object) -> Iterator[object]:
        nonlocal calls
        calls += 1
        with resolve_leased_promoted_marketplace_override(*args, **kwargs) as ov:  # type: ignore[arg-type]
            yield ov

    monkeypatch.setattr(
        _promoted_payload, "resolve_leased_promoted_marketplace_override", _counting_resolve
    )
    installation_updates.inventory()
    assert calls == 1


def test_inventory_bootstrap_and_staged_discovery_honor_repo_b_and_reject_staged_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify inventory A/B, launch-update bootstrap A/B, update_stage discovery, and staged mismatch refusal."""
    import argparse

    from agent_worktrees import (
        installation_updates,
        reconcile_deployment,
        update_auth_context,
        update_cli,
        update_launch_cli,
        update_stage,
    )

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    _make_stale_installed_plugins(copilot_home, {"agent-worktrees": "1.40.0-dev1"})
    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={
            "agent-worktrees": {"version": "1.47.1-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.1-dev1", "runtimeScope": "universal"},
        },
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "footprint-b",
        plugins={
            "agent-worktrees": {"version": "1.47.9-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.9-dev1", "runtimeScope": "universal"},
        },
    )
    _write_override_file(home, footprint_a)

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
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: repo_b)
    monkeypatch.setattr(
        update_runtime,
        "_registered_plugin_targets",
        lambda: {
            "agent-worktrees": update_runtime._RegisteredPluginTarget(
                repo_b, update_runtime._PluginActivation.ACTIVE
            ),
            "agent-bridge": update_runtime._RegisteredPluginTarget(
                repo_b, update_runtime._PluginActivation.ACTIVE
            ),
        },
    )

    # 1. inventory() sees repo-selected footprint B, not machine footprint A.
    inv = installation_updates.inventory()
    by_id = {row["id"]: row for row in inv["entries"]}
    assert by_id["agent-bridge"]["payload"] == "0.22.9-dev1"
    assert by_id["agent-worktrees"]["payload"] == "1.47.9-dev1"

    # 2. launch-update bootstrap plans and executes under repo-selected footprint B.
    observed_versions: list[str | None] = []

    def _fake_plan_pre_launch() -> dict[str, object]:
        pdir = reconcile.core_installed_payload_dir("agent-bridge")
        observed_versions.append(reconcile.payload_version(pdir) if pdir else None)
        if len(observed_versions) == 1:
            return {
                "action": "self-update",
                "updates": [
                    {
                        "service": "agent-bridge",
                        "phase": "runtime",
                        "payload_root": str(pdir),
                        "argv": ["true"],
                    }
                ],
            }
        return {"action": "continue", "updates": []}

    monkeypatch.setattr(update_cli, "_core_helper", lambda _n, fn: fn)
    monkeypatch.setattr(update_cli, "plan_pre_launch", _fake_plan_pre_launch)
    monkeypatch.setattr(update_launch_cli, "execution_diagnostic", lambda _u, *, staged=False: None)
    monkeypatch.setattr(reconcile, "_run_plan_step", lambda _a, _u, _l, *, output_fd=None: 0)
    rc_boot = update_launch_cli._execute_phase(
        argparse.Namespace(phase="bootstrap", defer_worktrees=False)
    )
    assert rc_boot == 0
    assert observed_versions == ["0.22.9-dev1", "0.22.9-dev1"]

    # 3. update_stage.discover_plugin_dir() honors the active promoted override, and
    #    _staged does NOT bypass payload_root mismatch checks when an override is active.
    discovered, layout = update_stage.discover_plugin_dir(home=home)
    assert discovered == (footprint_a / "marketplace" / "plugins" / "agent-worktrees").resolve()
    assert layout == "marketplace"

    stale_aw = copilot_home / "installed-plugins" / "copilot-extensions" / "agent-worktrees"
    logs: list[str] = []
    rc_staged_mismatch = reconcile_deployment.run_plan_step(
        ["bash", str(stale_aw / "scripts" / "install.sh"), "update"],
        {
            "service": "agent-worktrees",
            "phase": "runtime",
            "payload_root": str(stale_aw),
            "_staged": True,
            "environment": {},
        },
        logs.append,
    )
    assert rc_staged_mismatch == 3
    assert any("no longer matches the leased payload" in line for line in logs)


def test_staged_ab_flow_holds_lease_during_staging_and_matches_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Complete A/B staged flow: stage() leases B during fingerprinting and _staged_snapshot() accepts B."""
    import errno
    import sys

    from agent_worktrees import update_auth_context, update_launch_cli, update_stage

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={"agent-worktrees": {"version": "1.47.1-dev1", "runtimeScope": "universal"}},
    )
    footprint_b = _make_promoted_footprint(
        tmp_path / "footprint-b",
        plugins={"agent-worktrees": {"version": "1.47.9-dev1", "runtimeScope": "universal"}},
    )
    _write_override_file(home, footprint_a)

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
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: repo_b)
    monkeypatch.setattr(update_stage, "_run_copilot_update", lambda: (True, "ok"))

    lease_free_during_fingerprint: list[bool] = []
    real_fp = update_stage.fingerprint
    lock_b = footprint_b.parent / f".{footprint_b.name}.rw.lock"

    def _exclusive_free() -> bool:
        if sys.platform == "win32":
            return False
        import fcntl

        with lock_b.open("a+b") as stream:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN}:
                    return False
                raise
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            return True

    def _spy_fp(pdir: Path) -> str:
        lease_free_during_fingerprint.append(_exclusive_free())
        return real_fp(pdir)

    monkeypatch.setattr(update_stage, "fingerprint", _spy_fp)

    status_file = tmp_path / "stage-status.json"
    lock_file = tmp_path / "stage.lock"
    staged_res = update_stage.stage(status=status_file, lock=lock_file, home=home)
    expected_aw_b = (footprint_b / "marketplace" / "plugins" / "agent-worktrees").resolve()
    assert Path(staged_res["plugin_dir"]).resolve() == expected_aw_b
    assert staged_res["payload_version"] == "1.47.9-dev1"
    assert lease_free_during_fingerprint and all(v is False for v in lease_free_during_fingerprint)

    # Standalone _staged_snapshot() also leases B and accepts the staged status cleanly.
    lease_free_during_fingerprint.clear()
    snap_status, snap_digest = update_launch_cli._staged_snapshot(status_file)
    assert Path(snap_status["plugin_dir"]).resolve() == expected_aw_b
    assert len(snap_digest) == 64
    assert lease_free_during_fingerprint == [False]
    if sys.platform != "win32":
        assert _exclusive_free() is True


def test_two_repository_plan_portfolio_resolves_and_retains_target_repo_b_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When invocation selects A but registered/module targets belong to repo B, plan_portfolio resolves B and retains B's lease."""
    import argparse
    import errno
    import sys

    from agent_worktrees import project_update_controller, update_auth_context

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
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
    for fp in (footprint_a, footprint_b):
        _write_json(
            fp / "marketplace" / "plugins" / "agent-worktrees" / "modules.json",
            {"modules": [{"name": "agent-bridge", "source": "agent-bridge"}]},
        )
        for pname in ("agent-worktrees", "agent-bridge", "agent-dispatch"):
            script = fp / "marketplace" / "plugins" / pname / "scripts" / "install.sh"
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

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
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: repo_a)

    lock_b = footprint_b.parent / f".{footprint_b.name}.rw.lock"

    def _b_lock_free() -> bool:
        if sys.platform == "win32":
            return False
        import fcntl

        with lock_b.open("a+b") as stream:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in {errno.EACCES, errno.EAGAIN}:
                    return False
                raise
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            return True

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
        # Footprint B's read lease remains held inside dispatch_update after plan_portfolio returns!
        observed_b_lock_after_plan.append(_b_lock_free())
        return 0

    rc = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone
    )
    assert rc == 0
    assert observed_b_lock_after_plan == [False]
    if sys.platform != "win32":
        assert _b_lock_free() is True

    # Reverse direction: when enclosing scope is repo B (selects B), a nested target repo C
    # without a local marketplace must resolve machine-default A (NOT inherit B).
    repo_c = tmp_path / "repo-c"
    repo_c.mkdir()
    monkeypatch.setattr(update_auth_context, "_marketplace_context", lambda: repo_b)

    def _standalone_b_enclosing_c() -> int:
        # Enclosing scope resolves B
        assert reconcile.core_installed_payload_dir("agent-worktrees") == (
            footprint_b / "marketplace" / "plugins" / "agent-worktrees"
        ).resolve()
        # Nested target repo C (no local marketplace) resolves machine-default A!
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


def test_update_target_uses_target_repo_b_and_missing_module_in_b_blocks_without_a_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single-plugin update --target uses target repo B; missing module in B blocks instead of falling back to A."""
    import argparse

    from agent_worktrees import installation_updates, project_update_controller, update_auth_context

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(reconcile, "_home", lambda: home)
    monkeypatch.setattr(cfg, "copilot_home", lambda fallback_home=None: copilot_home)

    footprint_a = _make_promoted_footprint(
        tmp_path / "footprint-a",
        plugins={
            "agent-worktrees": {"version": "1.47.1-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.1-dev1", "runtimeScope": "universal"},
        },
    )
    footprint_b_full = _make_promoted_footprint(
        tmp_path / "footprint-b-full",
        plugins={
            "agent-worktrees": {"version": "1.47.9-dev1", "runtimeScope": "universal"},
            "agent-bridge": {"version": "0.22.9-dev1", "runtimeScope": "universal"},
        },
    )
    footprint_b_no_bridge = _make_promoted_footprint(
        tmp_path / "footprint-b-no-bridge",
        plugins={
            "agent-worktrees": {"version": "1.47.9-dev1", "runtimeScope": "universal"},
        },
    )
    for fp in (footprint_a, footprint_b_full, footprint_b_no_bridge):
        _write_json(
            fp / "marketplace" / "plugins" / "agent-worktrees" / "modules.json",
            {"modules": [{"name": "agent-bridge", "source": "agent-bridge"}]},
        )
        for pname in ("agent-worktrees", "agent-bridge"):
            pdir = fp / "marketplace" / "plugins" / pname
            if pdir.is_dir():
                script = pdir / "scripts" / "install.sh"
                script.parent.mkdir(parents=True, exist_ok=True)
                script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")

    _write_override_file(home, footprint_a)
    repo_a = tmp_path / "repo-a"
    repo_a.mkdir()
    repo_b_full = tmp_path / "repo-b-full"
    _write_json(
        repo_b_full / ".github" / "copilot" / "settings.local.json",
        {
            "extraKnownMarketplaces": {
                "copilot-extensions": {
                    "source": {
                        "source": "directory",
                        "path": (footprint_b_full / "marketplace").as_posix(),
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

    # 1. update --target agent-bridge invoked from repo A, target registered under repo B -> executes B's payload!
    executed_steps: list[update_runtime_plan.RuntimeUpdateStep] = []
    monkeypatch.setattr(
        update_runtime,
        "_registered_plugin_targets",
        lambda: {
            "agent-bridge": update_runtime._RegisteredPluginTarget(
                repo_b_full, update_runtime._PluginActivation.ACTIVE
            ),
        },
    )
    monkeypatch.setattr(update_runtime, "_refresh_marketplace", lambda _m, *, cwd=None: True)
    monkeypatch.setattr(update_runtime, "_update_one_plugin_payload", lambda _n, _m, *, cwd=None: "OK")
    def _record_step(step: update_runtime_plan.RuntimeUpdateStep) -> str:
        executed_steps.append(step)
        return "OK"

    monkeypatch.setattr(update_runtime, "_execute_runtime_step", _record_step)
    rc_target = project_update_controller.dispatch_update(
        argparse.Namespace(target="agent-bridge"),
        lambda _a: 0,
        lambda _a: None,
        lambda: installation_updates.update_target("agent-bridge"),
    )
    assert rc_target == 0
    assert len(executed_steps) == 1
    assert executed_steps[0].payload == (
        footprint_b_full / "marketplace" / "plugins" / "agent-bridge"
    ).resolve()
    assert executed_steps[0].target_version == "0.22.9-dev1"

    # 2. A contains agent-bridge, but target repo B's footprint omits agent-bridge -> blocks instead of falling back to A!
    plugin_dir_a = (footprint_a / "marketplace" / "plugins" / "agent-worktrees").resolve()
    steps_missing = update_runtime_plan.plan_modules(
        plugin_dir_a,
        "linux",
        None,
        targets={
            "agent-bridge": update_runtime._RegisteredPluginTarget(
                repo_b_missing, update_runtime._PluginActivation.ACTIVE
            ),
        },
    )
    assert len(steps_missing) == 1
    assert steps_missing[0].name == "agent-bridge"
    assert steps_missing[0].status == "payload not installed"
    assert steps_missing[0].payload == Path()

    # 3. inventory() with invocation repo A + target repo B reports B's payload/version for B's target row.
    inv_ab = installation_updates.inventory()
    rows_ab = {row["id"]: row for row in inv_ab["entries"]}
    assert rows_ab["agent-worktrees"]["payload"] == "1.47.1-dev1"
    assert rows_ab["agent-bridge"]["payload"] == "0.22.9-dev1"


def test_acquisition_and_planning_share_single_leased_selection_across_mid_run_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the override switches A->B after dispatch_update opens its scope, acquisition and planning both stay on leased A."""
    import argparse

    from agent_worktrees import project_update_controller, update_auth_context
    from agent_worktrees import promoted_footprint_overlay as pfo

    home = tmp_path / "home"
    copilot_home = home / ".copilot"
    suite_root = home / ".copilot-extensions"
    monkeypatch.delenv(OVERRIDE_ENV, raising=False)
    monkeypatch.delenv(OVERRIDE_DISABLE_ENV, raising=False)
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
        # Simulate override switching from A -> B AFTER dispatch_update opened its scope.
        _write_override_file(home, footprint_b)
        with pfo.promoted_acquisition_contexts([repo], fallback_resolver=lambda: None) as ctx_map:
            assert ctx_map[repo] == repo
        settings_local = json.loads(
            (repo / ".github" / "copilot" / "settings.local.json").read_text(encoding="utf-8")
        )
        stamped = Path(
            settings_local["extraKnownMarketplaces"]["copilot-extensions"]["source"]["path"]
        ).resolve()
        # Both acquisition's stamped marketplace AND runtime planning's payload use the SAME leased A!
        assert stamped == (footprint_a / "marketplace").resolve()
        bridge_dir = reconcile.core_installed_payload_dir("agent-bridge")
        assert bridge_dir == (footprint_a / "marketplace" / "plugins" / "agent-bridge").resolve()
        return 0

    rc = project_update_controller.dispatch_update(
        argparse.Namespace(), lambda _a: 0, lambda _a: None, _standalone
    )
    assert rc == 0
