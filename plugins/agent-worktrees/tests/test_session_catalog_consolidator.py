"""Strictly typed tests for single-hook session launcher & static catalog consolidation."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
from pathlib import Path
from types import ModuleType

import pytest

_PLUGIN = Path(__file__).resolve().parents[1]
_SCRIPT = _PLUGIN / "scripts" / "session_catalog_consolidator.py"


def _load_consolidator() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "agent_worktrees_session_catalog_consolidator_under_test", _SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _make_sibling_plugin(
    plugins_root: Path,
    name: str,
    *,
    commands: list[str] | None = None,
    has_own_guidance_hook: bool = False,
    with_emit_catalog: bool = True,
) -> Path:
    plugin_dir = plugins_root / name
    (plugin_dir / "bin").mkdir(parents=True)
    (plugin_dir / "scripts").mkdir(parents=True)
    cmd_list = commands or [name]
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0"}), encoding="utf-8"
    )
    if len(cmd_list) == 1:
        pi_payload: dict[str, object] = {
            "schema": "copilot-extensions.payload-invocation",
            "version": 1,
            "command": cmd_list[0],
            "purpose": f"Run {cmd_list[0]}",
        }
    else:
        pi_payload = {
            "schema": "copilot-extensions.payload-invocation",
            "version": 1,
            "commands": [
                {"id": c, "relativePath": f"bin/{c}", "purpose": f"Run {c}"} for c in cmd_list
            ],
        }
    (plugin_dir / "payload-invocation.json").write_text(json.dumps(pi_payload), encoding="utf-8")
    for cmd in cmd_list:
        ps1 = plugin_dir / "bin" / f"{cmd}.ps1"
        ps1.write_text("Write-Output 'ok'\n", encoding="utf-8")
        cmd_file = plugin_dir / "bin" / f"{cmd}.cmd"
        cmd_file.write_text("@echo off\r\necho ok\r\n", encoding="utf-8")
        posix = plugin_dir / "bin" / cmd
        posix.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        if os.name != "nt":
            posix.chmod(0o755)
    hooks_entries = (
        [
            {
                "type": "command",
                "bash": "bash scripts/write-session-guidance.sh",
                "powershell": "& scripts\\write-session-guidance.ps1",
            }
        ]
        if has_own_guidance_hook
        else []
    )
    (plugin_dir / "hooks.json").write_text(
        json.dumps({"version": 1, "hooks": {"sessionStart": hooks_entries}}),
        encoding="utf-8",
    )
    if with_emit_catalog:
        (plugin_dir / "scripts" / "emit_command_catalog.py").write_text(
            f"def render_context(*, windows=None):\n"
            f"    return '## {name} session command catalog\\n\\nInvoke `{cmd_list[0]}`.'\n",
            encoding="utf-8",
        )
    return plugin_dir


def _enable_plugins(copilot_home: Path, *names: str) -> None:
    copilot_home.mkdir(parents=True, exist_ok=True)
    (copilot_home / "settings.json").write_text(
        json.dumps({"enabledPlugins": {f"{name}@copilot-extensions": True for name in names}}),
        encoding="utf-8",
    )


def test_consolidator_materializes_launchers_and_static_catalogs_in_one_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    consolidator = _load_consolidator()
    home = tmp_path / "home"
    home.mkdir()
    _enable_plugins(home / ".copilot", "agent-bridge", "agent-logger", "agent-ssh")
    monkeypatch.setenv("COPILOT_HOME", str(home / ".copilot"))
    plugins_root = tmp_path / "plugins"
    plugins_root.mkdir()

    _make_sibling_plugin(plugins_root, "agent-bridge", has_own_guidance_hook=False)
    _make_sibling_plugin(
        plugins_root,
        "agent-logger",
        commands=["agent-logger", "session-sync"],
        has_own_guidance_hook=False,
    )
    _make_sibling_plugin(
        plugins_root,
        "agent-ssh",
        has_own_guidance_hook=True,
    )
    # Cached sibling with NO activation entry must remain inactive (never shimmed or rendered).
    _make_sibling_plugin(plugins_root, "agent-unactivated", has_own_guidance_hook=False)

    # Default mode is PATH-first: `.local/bin` forwarders are materialized, while
    # static per-plugin session-guidance files are omitted.
    result = consolidator.materialize_session_launchers_and_catalogs(
        "session-abc-123",
        home=home,
        plugins_root=plugins_root,
        windows=(os.name == "nt"),
    )
    assert result is not None
    assert sorted(c.command_id for c in result.commands) == [
        "agent-bridge",
        "agent-logger",
        "agent-ssh",
        "session-sync",
    ]
    assert result.written_guidance == ()

    bin_dir = home / ".copilot" / "session-state" / "session-abc-123" / ".local" / "bin"
    assert result.bin_dir == bin_dir.resolve()
    if os.name == "nt":
        assert (bin_dir / "agent-bridge.ps1").is_file()
        assert (bin_dir / "agent-bridge.cmd").is_file()
        assert (bin_dir / "session-sync.ps1").is_file()
    else:
        shim = bin_dir / "agent-bridge"
        assert shim.is_file()
        assert bool(shim.stat().st_mode & stat.S_IXUSR)

    bridge_guidance = (
        home
        / ".copilot"
        / "session-state"
        / "session-abc-123"
        / "instructions"
        / "agent-bridge"
        / "session-guidance.instructions.md"
    )
    index_file = (
        home
        / ".copilot"
        / "session-state"
        / "session-abc-123"
        / "instructions"
        / "copilot-extensions"
        / "command-catalog.instructions.md"
    )
    assert not bridge_guidance.exists()
    assert index_file.is_file()
    assert '"invocation": "path-first"' in index_file.read_text(encoding="utf-8")

    # Tripping PATH_FIRST_GUIDANCE_GUID reverts immediately to legacy static catalog emission.
    monkeypatch.setenv("CE_KILLSWITCH", "9c4e7a21-3f8b-4d19-a6e2-5b8d0f1e3c47")
    legacy_res = consolidator.materialize_session_launchers_and_catalogs(
        "session-abc-123",
        home=home,
        plugins_root=plugins_root,
        windows=(os.name == "nt"),
    )
    assert legacy_res is not None
    assert sorted(legacy_res.written_guidance) == ["agent-bridge", "agent-logger"]
    assert bridge_guidance.is_file()
    text = bridge_guidance.read_text(encoding="utf-8")
    assert "## agent-bridge session command catalog" in text
    assert "Session launcher shims" in text

    ssh_guidance = (
        home
        / ".copilot"
        / "session-state"
        / "session-abc-123"
        / "instructions"
        / "agent-ssh"
        / "session-guidance.instructions.md"
    )
    assert not ssh_guidance.exists()
    assert '"invocation": "session-launcher"' in index_file.read_text(encoding="utf-8")

    # Clearing CE_KILLSWITCH prunes the previously owned static catalog file again.
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    resumed_pf = consolidator.materialize_session_launchers_and_catalogs(
        "session-abc-123",
        home=home,
        plugins_root=plugins_root,
        windows=(os.name == "nt"),
    )
    assert resumed_pf is not None
    assert resumed_pf.written_guidance == ()
    assert not bridge_guidance.exists()


@pytest.mark.parametrize("bad_id", ("", "../escape", "a/b", "x" * 129))
def test_consolidator_rejects_unsafe_session_ids(tmp_path: Path, bad_id: str) -> None:
    consolidator = _load_consolidator()
    assert (
        consolidator.materialize_session_launchers_and_catalogs(
            bad_id,
            home=tmp_path,
            plugins_root=tmp_path,
        )
        is None
    )
    assert not (tmp_path / ".copilot").exists()


def test_consolidator_isolates_broken_sibling_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    consolidator = _load_consolidator()
    home = tmp_path / "home"
    home.mkdir()
    _enable_plugins(home / ".copilot", "agent-vault", "agent-broken")
    monkeypatch.setenv("COPILOT_HOME", str(home / ".copilot"))
    monkeypatch.setenv("CE_KILLSWITCH", "9c4e7a21-3f8b-4d19-a6e2-5b8d0f1e3c47")
    plugins_root = tmp_path / "plugins"
    plugins_root.mkdir()

    _make_sibling_plugin(plugins_root, "agent-vault", has_own_guidance_hook=False)
    broken = plugins_root / "agent-broken"
    (broken / "scripts").mkdir(parents=True)
    (broken / "payload-invocation.json").write_text("{not-json", encoding="utf-8")
    (broken / "scripts" / "emit_command_catalog.py").write_text(
        "raise RuntimeError('boom')\n", encoding="utf-8"
    )

    result = consolidator.materialize_session_launchers_and_catalogs(
        "session-fault-iso",
        home=home,
        plugins_root=plugins_root,
        windows=(os.name == "nt"),
    )
    assert result is not None
    assert [c.command_id for c in result.commands] == ["agent-vault"]
    assert list(result.written_guidance) == ["agent-vault"]


def test_consolidator_skips_disabled_plugins_and_reconciles_stale_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    consolidator = _load_consolidator()
    home = tmp_path / "home"
    copilot = home / ".copilot"
    copilot.mkdir(parents=True)
    repo_cwd = tmp_path / "repo"
    (repo_cwd / ".claude").mkdir(parents=True)
    (repo_cwd / ".github" / "copilot").mkdir(parents=True)
    monkeypatch.setenv("COPILOT_HOME", str(copilot))
    monkeypatch.setenv("CE_KILLSWITCH", "9c4e7a21-3f8b-4d19-a6e2-5b8d0f1e3c47")
    plugins_root = tmp_path / "copilot-extensions"
    plugins_root.mkdir()
    _make_sibling_plugin(plugins_root, "agent-vault", has_own_guidance_hook=False)
    _make_sibling_plugin(plugins_root, "agent-bridge", has_own_guidance_hook=False)
    _make_sibling_plugin(plugins_root, "agent-logger", has_own_guidance_hook=False)

    # User settings.json enables agent-bridge, disables agent-vault and agent-logger,
    # and includes an unqualified "agent-vault": true entry that MUST be ignored for
    # marketplace siblings.
    (copilot / "settings.json").write_text(
        json.dumps(
            {
                "enabledPlugins": {
                    "agent-bridge@copilot-extensions": True,
                    "agent-vault@copilot-extensions": False,
                    "agent-vault": True,
                    "agent-logger@copilot-extensions": False,
                }
            }
        ),
        encoding="utf-8",
    )
    (copilot / "settings.local.json").write_text(
        json.dumps({"enabledPlugins": {"agent-bridge@copilot-extensions": False}}),
        encoding="utf-8",
    )
    (repo_cwd / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"agent-logger@copilot-extensions": True}}),
        encoding="utf-8",
    )
    (repo_cwd / ".github" / "copilot" / "settings.local.json").write_text(
        json.dumps({"enabledPlugins": {"agent-bridge@copilot-extensions": False}}),
        encoding="utf-8",
    )

    # Untrusted repository MUST NOT override user disablement of agent-logger.
    untrusted_res = consolidator.materialize_session_launchers_and_catalogs(
        "session-untrusted",
        home=home,
        plugins_root=plugins_root,
        cwd=repo_cwd,
        windows=(os.name == "nt"),
    )
    assert untrusted_res is not None
    assert untrusted_res.commands == ()
    assert untrusted_res.written_guidance == ()

    # Now trust repo_cwd in Copilot config.json -> repo .claude/settings.json re-enables agent-logger.
    (copilot / "config.json").write_text(
        json.dumps({"trustedFolders": [str(repo_cwd.resolve())]}),
        encoding="utf-8",
    )

    # Foreign file written by another writer must never be deleted by reconciliation.
    foreign = (
        copilot
        / "session-state"
        / "session-reconcile"
        / "instructions"
        / "agent-ssh"
        / "session-guidance.instructions.md"
    )
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_text("# foreign writer\n", encoding="utf-8")

    first = consolidator.materialize_session_launchers_and_catalogs(
        "session-reconcile",
        home=home,
        plugins_root=plugins_root,
        cwd=repo_cwd,
        windows=(os.name == "nt"),
    )
    assert first is not None
    assert [c.command_id for c in first.commands] == ["agent-logger"]
    assert list(first.written_guidance) == ["agent-logger"]

    logger_guidance = (
        copilot
        / "session-state"
        / "session-reconcile"
        / "instructions"
        / "agent-logger"
        / "session-guidance.instructions.md"
    )
    index_file = (
        copilot
        / "session-state"
        / "session-reconcile"
        / "instructions"
        / "copilot-extensions"
        / "command-catalog.instructions.md"
    )
    assert logger_guidance.is_file()
    assert index_file.is_file()

    # If another writer replaces a previously owned guidance file before the next pass,
    # content-hash receipt verification must preserve the other writer's file.
    logger_guidance.write_text("# replaced by another writer\n", encoding="utf-8")

    # Now disable agent-logger too -> resume refresh prunes our unmodified index & shim,
    # preserves the foreign file AND preserves the replaced logger_guidance.
    (repo_cwd / ".github" / "copilot" / "settings.local.json").write_text(
        json.dumps(
            {
                "enabledPlugins": {
                    "agent-bridge@copilot-extensions": False,
                    "agent-logger@copilot-extensions": False,
                }
            }
        ),
        encoding="utf-8",
    )
    second = consolidator.materialize_session_launchers_and_catalogs(
        "session-reconcile",
        home=home,
        plugins_root=plugins_root,
        cwd=repo_cwd,
        windows=(os.name == "nt"),
    )
    assert second is not None
    assert second.commands == ()
    assert not index_file.exists()
    assert logger_guidance.read_text(encoding="utf-8") == "# replaced by another writer\n"
    assert foreign.is_file()


def test_output_dir_pipeline_forwarding_and_locked_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    consolidator = _load_consolidator()
    home = tmp_path / "home"
    home.mkdir()
    # Non-default COPILOT_HOME differs from home/.copilot: settings & installed
    # plugins live under COPILOT_HOME while session artifacts stay under home/.copilot/session-state.
    custom_copilot = tmp_path / "custom-copilot-home"
    _enable_plugins(custom_copilot, "agent-custom", "agent-cmd")
    monkeypatch.setenv("COPILOT_HOME", str(custom_copilot))
    plugins_root = tmp_path / "copilot-extensions"
    custom = plugins_root / "agent-custom"
    (custom / "bin" / "payload").mkdir(parents=True)
    (custom / "scripts").mkdir(parents=True)
    (custom / "plugin.json").write_text(
        json.dumps({"name": "agent-custom", "version": "1.0.0"}), encoding="utf-8"
    )
    (custom / "payload-invocation.json").write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.payload-invocation",
                "version": 1,
                "outputDir": "bin/payload",
                "command": "agent-custom",
                "purpose": "Custom outputDir command",
            }
        ),
        encoding="utf-8",
    )
    ps1 = custom / "bin" / "payload" / "agent-custom.ps1"
    ps1.write_text("Write-Output 'ok'\n", encoding="utf-8")
    (custom / "hooks.json").write_text(
        json.dumps({"version": 1, "hooks": {"sessionStart": []}}), encoding="utf-8"
    )

    # CMD-preferring plugin (windowsCatalogShim: "cmd", e.g. agent-mcp / agent-pull-requests).
    cmd_plugin = plugins_root / "agent-cmd"
    (cmd_plugin / "bin").mkdir(parents=True)
    (cmd_plugin / "scripts").mkdir(parents=True)
    (cmd_plugin / "plugin.json").write_text(
        json.dumps({"name": "agent-cmd", "version": "1.0.0"}), encoding="utf-8"
    )
    (cmd_plugin / "payload-invocation.json").write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.payload-invocation",
                "version": 1,
                "command": "agent-cmd",
                "windowsCatalogShim": "cmd",
                "purpose": "CMD-first stdio command",
            }
        ),
        encoding="utf-8",
    )
    (cmd_plugin / "bin" / "agent-cmd.ps1").write_text("Write-Output 'ps1'\n", encoding="utf-8")
    cmd_target = cmd_plugin / "bin" / "agent-cmd.cmd"
    cmd_target.write_text("@echo off\r\necho cmd\r\n", encoding="utf-8")
    (cmd_plugin / "hooks.json").write_text(
        json.dumps({"version": 1, "hooks": {"sessionStart": []}}), encoding="utf-8"
    )

    # 1. Non-default outputDir (`bin/payload`), windowsCatalogShim: "cmd", PowerShell pipeline
    #    input, and non-default COPILOT_HOME artifact placement under home/.copilot/session-state.
    res = consolidator.materialize_session_launchers_and_catalogs(
        "session-output-dir",
        home=home,
        plugins_root=plugins_root,
        windows=True,
    )
    assert res is not None
    assert (
        res.session_dir == (home / ".copilot" / "session-state" / "session-output-dir").resolve()
    )
    assert not (custom_copilot / "session-state").exists()
    by_id = {c.command_id: c for c in res.commands}
    assert by_id["agent-custom"].target_path == ps1.resolve()
    assert by_id["agent-cmd"].launcher_path.name == "agent-cmd.cmd"
    assert by_id["agent-cmd"].target_path == cmd_target.resolve()
    shim_text = by_id["agent-custom"].launcher_path.read_text(encoding="utf-8")
    assert "$MyInvocation.ExpectingInput" in shim_text
    assert "(Get-Variable input -ValueOnly) |" in shim_text

    # 2. Overlapping launch: ownership flips while waiting for the shared lock before mutation.
    lock_entries = 0
    is_owner = True

    @contextmanager
    def _tracking_lock() -> Iterator[None]:
        nonlocal lock_entries, is_owner
        lock_entries += 1
        # Simulate newer launch taking ownership right as the older launch acquires the lock for its write.
        if lock_entries >= 2:
            is_owner = False
        yield

    by_id["agent-custom"].launcher_path.write_text("# newer launch shim\n", encoding="utf-8")
    preempted = consolidator.materialize_session_launchers_and_catalogs(
        "session-output-dir",
        home=home,
        plugins_root=plugins_root,
        windows=True,
        is_current_owner=lambda: is_owner,
        mutation_lock=_tracking_lock,
    )
    assert preempted is None
    assert lock_entries >= 2
    assert (
        by_id["agent-custom"].launcher_path.read_text(encoding="utf-8") == "# newer launch shim\n"
    )

    # 3. Mid-pass preemption after publishing one shim still records ownership incrementally,
    #    so a later launch with that plugin disabled removes the already-published shim.
    mid_entries = 0
    mid_owner = True

    @contextmanager
    def _mid_preempt_lock() -> Iterator[None]:
        nonlocal mid_entries, mid_owner
        mid_entries += 1
        # Allow initial check (1) and first plugin's shim write (2), then preempt before second plugin (3).
        if mid_entries >= 3:
            mid_owner = False
        yield

    partial = consolidator.materialize_session_launchers_and_catalogs(
        "session-mid-preempt",
        home=home,
        plugins_root=plugins_root,
        windows=True,
        is_current_owner=lambda: mid_owner,
        mutation_lock=_mid_preempt_lock,
    )
    assert partial is None
    first_shim = (
        home
        / ".copilot"
        / "session-state"
        / "session-mid-preempt"
        / ".local"
        / "bin"
        / "agent-cmd.cmd"
    )
    assert first_shim.is_file()
    # Now disable both plugins -> newer launch reconciles and removes the incrementally recorded shim.
    (custom_copilot / "settings.json").write_text(
        json.dumps({"enabledPlugins": {}}), encoding="utf-8"
    )
    cleaned = consolidator.materialize_session_launchers_and_catalogs(
        "session-mid-preempt",
        home=home,
        plugins_root=plugins_root,
        windows=True,
    )
    assert cleaned is not None
    assert cleaned.commands == ()
    assert not first_shim.exists()


def test_hook_client_production_loader_deployed_root_preemption_and_failure_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Production loading via hook_client._load_sibling must succeed (sys.modules registered).
    hc_spec = importlib.util.spec_from_file_location(
        "_test_hook_client_prod_load", _PLUGIN / "scripts" / "hook_client.py"
    )
    assert hc_spec is not None and hc_spec.loader is not None
    hc_mod = importlib.util.module_from_spec(hc_spec)
    sys.modules[hc_spec.name] = hc_mod
    hc_spec.loader.exec_module(hc_mod)
    loaded = hc_mod._load_sibling("session_catalog_consolidator.py")
    assert loaded is not None
    assert callable(loaded.materialize_session_launchers_and_catalogs)

    # 2. Installer helper copy lists all include session_catalog_consolidator.py and path_first_guidance.py.
    for rel in (
        "src/agent_worktrees/installer.py",
        "scripts/install.ps1",
        "scripts/install.sh",
    ):
        text_rel = (_PLUGIN / rel).read_text(encoding="utf-8")
        assert "session_catalog_consolidator.py" in text_rel, rel
        assert "path_first_guidance.py" in text_rel, rel

    # 3. Deployed copy under ~/.agent-worktrees/bin resolves installed-plugins/copilot-extensions,
    #    never scanning Path.home() or _direct.
    home = tmp_path / "home"
    copilot = home / ".copilot"
    installed = copilot / "installed-plugins" / "copilot-extensions"
    installed.mkdir(parents=True)
    _enable_plugins(copilot, "agent-vault")
    _make_sibling_plugin(installed, "agent-vault", has_own_guidance_hook=False)
    deployed_bin = home / ".agent-worktrees" / "bin"
    deployed_bin.mkdir(parents=True)
    deployed_copy = deployed_bin / "session_catalog_consolidator.py"
    deployed_copy.write_text(_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    (deployed_bin / "path_first_guidance.py").write_text(
        (_PLUGIN / "scripts" / "path_first_guidance.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    monkeypatch.setenv("COPILOT_HOME", str(copilot))
    monkeypatch.setenv("CE_KILLSWITCH", "9c4e7a21-3f8b-4d19-a6e2-5b8d0f1e3c47")
    dep_spec = importlib.util.spec_from_file_location("_test_deployed_consolidator", deployed_copy)
    assert dep_spec is not None and dep_spec.loader is not None
    dep_mod = importlib.util.module_from_spec(dep_spec)
    sys.modules[dep_spec.name] = dep_mod
    dep_spec.loader.exec_module(dep_mod)
    dep_res = dep_mod.materialize_session_launchers_and_catalogs(
        "session-deployed",
        home=home,
        windows=(os.name == "nt"),
    )
    assert dep_res is not None
    assert [c.command_id for c in dep_res.commands] == ["agent-vault"]

    # 4. Rendering failure publishes explicit unavailable notice instead of leaving stale guidance.
    vault_guidance = (
        copilot
        / "session-state"
        / "session-deployed"
        / "instructions"
        / "agent-vault"
        / "session-guidance.instructions.md"
    )
    assert "## agent-vault session command catalog" in vault_guidance.read_text(encoding="utf-8")
    (installed / "agent-vault" / "scripts" / "emit_command_catalog.py").write_text(
        "raise RuntimeError('broken')\n", encoding="utf-8"
    )
    dep_mod.materialize_session_launchers_and_catalogs(
        "session-deployed",
        home=home,
        windows=(os.name == "nt"),
    )
    degraded = vault_guidance.read_text(encoding="utf-8")
    assert "Command catalog unavailable" in degraded
    assert "## agent-vault session command catalog" not in degraded

    # 5. Preempted older launch must not overwrite newer launch artifacts.
    vault_guidance.write_text("# newer launch wins\n", encoding="utf-8")
    preempted = dep_mod.materialize_session_launchers_and_catalogs(
        "session-deployed",
        home=home,
        windows=(os.name == "nt"),
        is_current_owner=lambda: False,
    )
    assert preempted is None
    assert vault_guidance.read_text(encoding="utf-8") == "# newer launch wins\n"
