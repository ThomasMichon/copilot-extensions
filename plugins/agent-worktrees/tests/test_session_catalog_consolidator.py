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


def test_consolidator_skips_explicitly_disabled_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    consolidator = _load_consolidator()
    home = tmp_path / "home"
    copilot = home / ".copilot"
    copilot.mkdir(parents=True)
    (copilot / "settings.json").write_text(
        json.dumps(
            {
                "installed_plugins": [
                    {
                        "name": "agent-vault",
                        "marketplace": "copilot-extensions",
                        "enabled": False,
                    },
                    {
                        "name": "agent-bridge",
                        "marketplace": "copilot-extensions",
                        "enabled": True,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("COPILOT_HOME", str(copilot))
    plugins_root = tmp_path / "copilot-extensions"
    plugins_root.mkdir()
    _make_sibling_plugin(plugins_root, "agent-vault", has_own_guidance_hook=False)
    _make_sibling_plugin(plugins_root, "agent-bridge", has_own_guidance_hook=False)

    result = consolidator.materialize_session_launchers_and_catalogs(
        "session-disabled-check",
        home=home,
        plugins_root=plugins_root,
        windows=(os.name == "nt"),
    )
    assert result is not None
    assert [c.command_id for c in result.commands] == ["agent-bridge"]
    assert list(result.written_guidance) == ["agent-bridge"]

