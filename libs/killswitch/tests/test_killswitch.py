"""Unit tests for agent_killswitch (subsystem + incremental-behavior GUID table)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import agent_killswitch as ks

SAMPLE_GUID = "fd8e4b10-5c2a-4e91-8b3d-1a7c9e20f411"
OTHER_GUID = "7f4c9a12-3b8e-4d10-9a21-8c5e1b04d9f2"


def test_default_state_is_untripped_and_fails_open_when_absent(tmp_path: Path) -> None:
    table = tmp_path / "killSwitches" / "killswitch-table.json"
    env = {"CE_KILLSWITCH_TABLE_FILE": str(table)}
    assert ks.tripped(SAMPLE_GUID, environ=env) is False
    assert ks.tripped("hooks.pre_tool", environ=env) is False
    assert ks.breakglass_active(environ=env) is False


def test_trip_and_reset_guid_and_hierarchical_subsystem(tmp_path: Path) -> None:
    table = tmp_path / "killSwitches" / "killswitch-table.json"
    env = {"CE_KILLSWITCH_TABLE_FILE": str(table)}

    # Dry-run leaves disk untouched
    preview = ks.trip(SAMPLE_GUID, reason="regression in batch lookup", dry_run=True, environ=env)
    assert preview["dry_run"] is True
    assert not table.exists()
    assert ks.tripped(SAMPLE_GUID, environ=env) is False

    # Real trip persists and flips tripped() immediately
    ks.trip(SAMPLE_GUID.upper(), reason="regression in batch lookup", environ=env)
    assert ks.tripped(SAMPLE_GUID, environ=env) is True
    assert ks.tripped(OTHER_GUID, environ=env) is False

    # Hierarchical subsystem trip (`dispatch.roles` trips `dispatch.roles.reviewer`)
    ks.trip("dispatch.roles", reason="pausing roles during triage", environ=env)
    assert ks.tripped("dispatch.roles", environ=env) is True
    assert ks.tripped("dispatch.roles.reviewer", environ=env) is True
    assert ks.tripped("dispatch.allocations", environ=env) is False

    # Reset single GUID preserves subsystem switch
    res = ks.reset(SAMPLE_GUID, environ=env)
    assert res["removed"] is True
    assert ks.tripped(SAMPLE_GUID, environ=env) is False
    assert ks.tripped("dispatch.roles.reviewer", environ=env) is True

    # Reset --all removes the file cleanly when empty
    ks.reset(clear_all=True, environ=env)
    assert not table.exists()
    assert ks.tripped("dispatch.roles", environ=env) is False


def test_hand_edited_emergency_json_arrays_and_off_strings(tmp_path: Path) -> None:
    table = tmp_path / "killswitch-table.json"
    table.write_text(
        json.dumps(
            {
                "subsystems": {
                    "hooks.pre_tool": "off",
                    "updates.auto": False,
                    "hooks.session_start": "on",
                },
                "tripped_guids": [SAMPLE_GUID],
            }
        ),
        encoding="utf-8",
    )
    env = {"CE_KILLSWITCH_TABLE_FILE": str(table)}
    assert ks.tripped(SAMPLE_GUID, environ=env) is True
    assert ks.tripped("hooks.pre_tool", environ=env) is True
    assert ks.tripped("updates.auto", environ=env) is True
    assert ks.tripped("hooks.session_start", environ=env) is False


def test_default_killswitches_yaml_block_syntax_without_pyyaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins

    real_import = builtins.__import__

    def no_yaml_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "yaml":
            raise ImportError("yaml unavailable")
        return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(builtins, "__import__", no_yaml_import)
    yaml_file = tmp_path / "killswitches.yaml"
    yaml_file.write_text(
        "version: 1\n"
        "subsystems:\n"
        "  hooks.pre_tool: off\n"
        "  hooks.session_start: on\n"
        "tripped_guids:\n"
        f'  - "{SAMPLE_GUID}"\n',
        encoding="utf-8",
    )
    env = {"COPILOT_EXTENSIONS_DURABLE_HOME": str(tmp_path)}
    assert ks.table_path(environ=env) == yaml_file
    assert ks.tripped(SAMPLE_GUID, environ=env) is True
    assert ks.tripped("hooks.pre_tool", environ=env) is True
    assert ks.tripped("hooks.session_start", environ=env) is False


def test_env_overrides_and_breakglass_without_disk_writes(tmp_path: Path) -> None:
    table = tmp_path / "absent.json"
    env = {
        "CE_KILLSWITCH_TABLE_FILE": str(table),
        "CE_KILLSWITCH": f"{OTHER_GUID}, dispatch.allocations",
        "CE_BREAKGLASS": "1",
    }
    assert ks.breakglass_active(environ=env) is True
    assert ks.tripped("hooks.anchor_guard", environ=env) is True
    assert ks.tripped("hooks.pre_tool", environ=env) is True
    assert ks.tripped(OTHER_GUID, environ=env) is True
    assert ks.tripped("dispatch.allocations", environ=env) is True
    assert ks.tripped(SAMPLE_GUID, environ=env) is False


def test_legacy_companion_files_bridge_cleanly(tmp_path: Path) -> None:
    ks_dir = tmp_path / "killSwitches"
    ks_dir.mkdir()
    (ks_dir / "pretool-killswitch.json").write_text('{"active": true}', encoding="utf-8")
    (ks_dir / "bootstrap-killswitch.json").write_text('{"active": true}', encoding="utf-8")
    env = {"COPILOT_EXTENSIONS_DURABLE_HOME": str(tmp_path)}
    assert ks.tripped("hooks.pre_tool", environ=env) is True
    assert ks.tripped("hooks.anchor_guard", environ=env) is True
    assert ks.tripped("updates.bootstrap", environ=env) is True
    assert ks.tripped(SAMPLE_GUID, environ=env) is False


def test_corrupt_json_fails_open_and_deduplicates_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    table = tmp_path / "broken.json"
    table.write_text("{not-json", encoding="utf-8")
    env = {"CE_KILLSWITCH_TABLE_FILE": str(table)}
    assert ks.tripped(SAMPLE_GUID, environ=env) is False
    assert ks.tripped(SAMPLE_GUID, environ=env) is False
    err_lines = [
        ln for ln in capsys.readouterr().err.splitlines() if "ignoring invalid state" in ln
    ]
    assert len(err_lines) == 1


def test_cli_round_trip_and_registry_guids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    table = tmp_path / "table.json"
    registry = tmp_path / "registry.json"
    registry.write_text(
        json.dumps(
            {
                "schema": "copilot-extensions.killswitch-registry",
                "version": 1,
                "guids": [
                    {
                        "guid": SAMPLE_GUID,
                        "component": "worktree-manager",
                        "introduced_on": "2026-01-01",
                        "bake_days": 14,
                        "summary": "Agent TTY guard",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(table))

    assert ks.run_cli(["check", SAMPLE_GUID]) == 1
    assert ks.run_cli(["trip", SAMPLE_GUID, "--reason", "smoke", "--json"]) == 0
    capsys.readouterr()
    assert ks.run_cli(["check", SAMPLE_GUID]) == 0

    assert ks.run_cli(["guids", "--json"], registry_path=registry) == 0
    guids_out = json.loads(capsys.readouterr().out)
    assert guids_out["guids"][0]["tripped"] is True
    assert guids_out["guids"][0]["baked"] is True

    assert ks.run_cli(["reset", SAMPLE_GUID, "--json"]) == 0
    capsys.readouterr()
    assert ks.run_cli(["check", SAMPLE_GUID]) == 1
