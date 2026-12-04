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
                {"id": c, "relativePath": f"bin/{c}", "purpose": f"Run {c}"}
                for c in cmd_list
            ],
        }
    (plugin_dir / "payload-invocation.json").write_text(
        json.dumps(pi_payload), encoding="utf-8"
    )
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
        [{"type": "command", "bash": "bash scripts/write-session-guidance.sh", "powershell": "& scripts\\write-session-guidance.ps1"}]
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


def test_consolidator_materializes_launchers_and_static_catalogs_in_one_pass(
    tmp_path: Path,
) -> None:
    consolidator = _load_consolidator()
    home = tmp_path / "home"
    home.mkdir()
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
    # Static-catalog plugins get consolidated session guidance; dynamic hook owners are skipped.
    assert sorted(result.written_guidance) == ["agent-bridge", "agent-logger"]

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

    index_file = (
        home
        / ".copilot"
        / "session-state"
        / "session-abc-123"
        / "instructions"
        / "copilot-extensions"
        / "command-catalog.instructions.md"
    )
    assert index_file.is_file()
    assert "copilot-extensions.consolidated-command-catalog" in index_file.read_text(
        encoding="utf-8"
    )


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


def test_consolidator_isolates_broken_sibling_plugin(tmp_path: Path) -> None:
    consolidator = _load_consolidator()
    home = tmp_path / "home"
    home.mkdir()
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
    plugins_root = tmp_path / "copilot-extensions"
    plugins_root.mkdir()
    _make_sibling_plugin(plugins_root, "agent-vault", has_own_guidance_hook=False)
    _make_sibling_plugin(plugins_root, "agent-bridge", has_own_guidance_hook=False)
    _make_sibling_plugin(plugins_root, "agent-logger", has_own_guidance_hook=False)

    # User settings.json disables agent-vault and agent-logger; user settings.local.json
    # disables agent-bridge; repo .claude/settings.json re-enables agent-logger;
    # repo .github/copilot/settings.local.json keeps agent-bridge disabled.
    (copilot / "settings.json").write_text(
        json.dumps(
            {
                "enabledPlugins": {
                    "agent-vault@copilot-extensions": False,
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
    from contextlib import contextmanager
    from collections.abc import Iterator

    consolidator = _load_consolidator()
    home = tmp_path / "home"
    copilot = home / ".copilot"
    copilot.mkdir(parents=True)
    monkeypatch.setenv("COPILOT_HOME", str(copilot))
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

    # 1. Non-default outputDir (`bin/payload`) is respected and PowerShell shim forwards pipeline input.
    res = consolidator.materialize_session_launchers_and_catalogs(
        "session-output-dir",
        home=home,
        plugins_root=plugins_root,
        windows=True,
    )
    assert res is not None
    assert len(res.commands) == 1
    assert res.commands[0].target_path == ps1.resolve()
    shim_text = res.commands[0].launcher_path.read_text(encoding="utf-8")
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

    res.commands[0].launcher_path.write_text("# newer launch shim\n", encoding="utf-8")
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
    assert res.commands[0].launcher_path.read_text(encoding="utf-8") == "# newer launch shim\n"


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

    # 2. Installer helper copy lists all include session_catalog_consolidator.py.
    for rel in (
        "src/agent_worktrees/installer.py",
        "scripts/install.ps1",
        "scripts/install.sh",
    ):
        assert "session_catalog_consolidator.py" in (_PLUGIN / rel).read_text(
            encoding="utf-8"
        ), rel

    # 3. Deployed copy under ~/.agent-worktrees/bin resolves installed-plugins/copilot-extensions,
    #    never scanning Path.home() or _direct.
    home = tmp_path / "home"
    copilot = home / ".copilot"
    installed = copilot / "installed-plugins" / "copilot-extensions"
    installed.mkdir(parents=True)
    _make_sibling_plugin(installed, "agent-vault", has_own_guidance_hook=False)
    deployed_bin = home / ".agent-worktrees" / "bin"
    deployed_bin.mkdir(parents=True)
    deployed_copy = deployed_bin / "session_catalog_consolidator.py"
    deployed_copy.write_text(_SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setenv("COPILOT_HOME", str(copilot))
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


