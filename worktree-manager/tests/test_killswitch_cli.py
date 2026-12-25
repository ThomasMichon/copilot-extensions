"""Tests for Worktree Manager's killswitch CLI and GUID-gated agent-session TUI guard."""

from __future__ import annotations

import json
from pathlib import Path
import pytest

import worktree_manager.__main__ as wm_main
from worktree_manager import killswitch_cli


def test_manager_killswitch_cli_trip_status_guids_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    table = tmp_path / "killSwitches" / "killswitch-table.json"
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(table))

    assert wm_main.main(["killswitch", "guids", "--json"]) == 0
    guids_payload = json.loads(capsys.readouterr().out)
    assert any(
        item["guid"] == killswitch_cli.AGENT_TTY_GUARD_GUID and item["tripped"] is False
        for item in guids_payload["guids"]
    )

    assert (
        wm_main.main(
            [
                "killswitch",
                "trip",
                killswitch_cli.AGENT_TTY_GUARD_GUID,
                "--reason",
                "test revert",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert wm_main.main(["killswitch", "status", "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert killswitch_cli.AGENT_TTY_GUARD_GUID in st["tripped_guids"]

    assert wm_main.main(["killswitch", "reset", "--all", "--json"]) == 0
    capsys.readouterr()
    assert not table.exists()


def test_agent_session_guard_refuses_blocking_picker_and_reverts_when_guid_tripped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    table = tmp_path / "killSwitches" / "killswitch-table.json"
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(table))
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-1234")

    launched: list[str] = []

    def fake_picker(rest: list[str]) -> int:
        launched.append(rest[0])
        return 0

    monkeypatch.setattr(wm_main, "_cmd_picker", fake_picker)

    # Default (GUID not tripped): agent session calling `--project foo` refuses TUI with exit 2!
    rc = wm_main.main(["--project", "example-repo"])
    assert rc == 2
    assert launched == []
    assert "Refusing interactive Picker" in capsys.readouterr().err

    # Tripping AGENT_TTY_GUARD_GUID reverts immediately to legacy behavior without rollback!
    wm_main.main(
        ["killswitch", "trip", killswitch_cli.AGENT_TTY_GUARD_GUID, "--reason", "emergency revert"]
    )
    capsys.readouterr()
    rc_reverted = wm_main.main(["--project", "example-repo"])
    assert rc_reverted == 0
    assert launched == ["example-repo"]


def test_killswitch_yaml_and_env_overrides_and_materializer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import agent_killswitch as ks
    from worktree_manager.self_install_payload import _materialize_payload_pointers

    yaml_file = tmp_path / "killswitches.yaml"
    yaml_file.write_text(
        "version: 1\n"
        "subsystems:\n"
        "  hooks.pre_tool: off\n"
        "  hooks.session_start: on\n"
        "tripped_guids:\n"
        f'  - "{killswitch_cli.AGENT_TTY_GUARD_GUID}"\n',
        encoding="utf-8",
    )
    env = {"COPILOT_EXTENSIONS_DURABLE_HOME": str(tmp_path)}
    assert ks.table_path(environ=env) == yaml_file
    assert ks.tripped(killswitch_cli.AGENT_TTY_GUARD_GUID, environ=env) is True
    assert ks.tripped("hooks.pre_tool", environ=env) is True
    assert ks.tripped("hooks.session_start", environ=env) is False
    assert ks.tripped("hooks.anchor_guard", environ={**env, "CE_BREAKGLASS": "1"}) is True

    # Verify standalone payload materialization embeds libs/killswitch cleanly
    payload_dir = Path(__file__).resolve().parents[1]
    slot = tmp_path / "slot"
    slot.mkdir()
    shutil.copy2(payload_dir / "pyproject.toml", slot / "pyproject.toml")
    _materialize_payload_pointers(payload_dir, slot)
    assert (slot / "libs" / "killswitch" / "src" / "agent_killswitch" / "__init__.py").is_file()
    assert (slot / "libs" / "killswitch" / "src" / "agent_killswitch" / "_cli.py").is_file()


def test_reset_yaml_retires_or_masks_fallback_json_without_resurrection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agent_killswitch as ks

    env = {"COPILOT_EXTENSIONS_DURABLE_HOME": str(tmp_path)}
    fallback = tmp_path / "killSwitches" / "killswitch-table.json"
    fallback.parent.mkdir(parents=True)
    fallback.write_text(
        json.dumps({"subsystems": {"hooks.pre_tool": {"tripped": True}}}),
        encoding="utf-8",
    )
    yaml_file = tmp_path / "killswitches.yaml"
    yaml_file.write_text(
        "version: 1\nsubsystems:\n  dispatch.roles: false\n",
        encoding="utf-8",
    )
    assert ks.tripped("dispatch.roles", environ=env) is True

    # Resetting the last YAML entry retires the superseded fallback JSON so stale switches cannot resurrect.
    ks.reset("dispatch.roles", environ=env)
    assert not fallback.exists()
    assert ks.tripped("dispatch.roles", environ=env) is False
    assert ks.tripped("hooks.pre_tool", environ=env) is False

    # Even if unlinking the fallback fails (e.g. read-only directory), an empty authoritative file masks it.
    fallback.parent.mkdir(parents=True, exist_ok=True)
    fallback.write_text(
        json.dumps({"subsystems": {"hooks.pre_tool": {"tripped": True}}}),
        encoding="utf-8",
    )
    yaml_file.write_text("version: 1\nsubsystems:\n  dispatch.roles: false\n", encoding="utf-8")
    orig_unlink = Path.unlink

    def block_fallback_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == fallback:
            raise PermissionError("simulated read-only fallback")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", block_fallback_unlink)
    ks.reset(clear_all=True, environ=env)
    assert yaml_file.is_file()
    assert ks.table_path(environ=env) == yaml_file
    assert ks.tripped("hooks.pre_tool", environ=env) is False


def test_resident_picker_refuses_agent_session_unless_force_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from worktree_manager import resident_picker

    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "ks.json"))
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-resident-wm")
    monkeypatch.setattr(
        resident_picker,
        "consume",
        lambda args: (args[1], {"version": 1, "project": args[1], "headless": False}),
    )

    assert resident_picker.main(["--project", "demo"]) == 2
    assert "Refusing interactive Picker" in capsys.readouterr().err



def test_stdlib_yaml_preserves_unquoted_booleans_and_env_prefix_hierarchy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    import agent_killswitch as ks

    monkeypatch.setitem(sys.modules, "yaml", None)
    yaml_file = tmp_path / "killswitches.yaml"
    yaml_file.write_text(
        "version: 1\n"
        "subsystems:\n"
        "  hooks.session_start: true\n"
        "  hooks.pre_tool: false\n"
        "tripped_guids:\n"
        f"  {killswitch_cli.AGENT_TTY_GUARD_GUID}: false\n",
        encoding="utf-8",
    )
    env = {"COPILOT_EXTENSIONS_DURABLE_HOME": str(tmp_path)}
    assert ks.tripped("hooks.session_start", environ=env) is False
    assert ks.tripped("hooks.pre_tool", environ=env) is True
    assert ks.tripped(killswitch_cli.AGENT_TTY_GUARD_GUID, environ=env) is False

    # Inline flow syntax without PyYAML also preserves unquoted booleans.
    yaml_file.write_text(
        "version: 1\nsubsystems: {hooks.session_start: true, hooks.pre_tool: false}\n",
        encoding="utf-8",
    )
    assert ks.tripped("hooks.session_start", environ=env) is False
    assert ks.tripped("hooks.pre_tool", environ=env) is True

    # CE_KILLSWITCH honors parent subsystem prefix matching without disk I/O.
    env_override = {
        "COPILOT_EXTENSIONS_DURABLE_HOME": str(tmp_path / "nonexistent"),
        "CE_KILLSWITCH": "dispatch.roles",
    }
    assert ks.tripped("dispatch.roles.reviewer", environ=env_override) is True
    assert ks.tripped("dispatch.other", environ=env_override) is False


def test_status_reports_legacy_switches_in_json_and_human_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path))
    monkeypatch.delenv("CE_KILLSWITCH_TABLE_FILE", raising=False)

    legacy_dir = tmp_path / "killSwitches"
    legacy_dir.mkdir(parents=True)
    legacy_pretool = legacy_dir / "pretool-killswitch.json"
    legacy_pretool.write_text(
        json.dumps({"active": True, "reason": "paused pretool"}),
        encoding="utf-8",
    )

    assert wm_main.main(["killswitch", "check", "hooks.pre_tool"]) == 0
    assert wm_main.main(["killswitch", "status", "--json"]) == 0
    st_json = json.loads(capsys.readouterr().out)
    assert "hooks.pre_tool" in st_json["subsystems"]
    assert st_json["effective_subsystems"]["hooks.pre_tool"]["source"] == "legacy_file"
    assert str(legacy_pretool) in st_json["effective_subsystems"]["hooks.pre_tool"]["reset_hint"]
    assert len(st_json["legacy_switches"]) == 1

    assert wm_main.main(["killswitch", "status"]) == 0
    human_out = capsys.readouterr().out
    assert "All KillSwitches normal" not in human_out
    assert "hooks.pre_tool" in human_out
    assert str(legacy_pretool) in human_out
    assert "reset:" in human_out


def test_force_tty_escape_hatch_works_for_project_and_bare_picker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import worktree_manager.production_picker.picker_tui as picker_tui

    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "ks.json"))
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "session-force-tty")

    project_launches: list[str] = []
    front_door_launches: list[bool] = []

    def fake_cmd_picker(rest: list[str]) -> int:
        project_launches.append(rest[0])
        return 0

    def fake_front_door(_proj: str, front_door: bool = False) -> int:
        front_door_launches.append(front_door)
        return 0

    monkeypatch.setattr(wm_main, "_cmd_picker", fake_cmd_picker)
    monkeypatch.setattr(wm_main, "_run_production_picker", fake_front_door)
    monkeypatch.setattr(picker_tui, "_interactive_stdin", lambda _stream: True)

    # `--project NAME --force-tty` and `--force-tty --project NAME` both bypass the guard cleanly.
    assert wm_main.main(["--project", "example-repo", "--force-tty"]) == 0
    assert wm_main.main(["--force-tty", "--project", "example-repo-2"]) == 0
    assert project_launches == ["example-repo", "example-repo-2"]

    # Bare invocation inside an agent session skips front-door Picker unless `--force-tty` is passed.
    assert wm_main.main([]) == 0
    assert front_door_launches == []
    assert wm_main.main(["--force-tty"]) == 0
    assert front_door_launches == [True]


def test_round2_yaml_contract_guid_meta_error_guards_cache_lock_and_legacy_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    import agent_killswitch as ks

    # 1 & 2: Block-YAML contract + per-GUID flow/block `tripped: false` without PyYAML.
    monkeypatch.setitem(sys.modules, "yaml", None)
    guid_active = "11111111-2222-4333-8444-555555555555"
    guid_inactive_block = "22222222-3333-4444-8555-666666666666"
    guid_inactive_flow = killswitch_cli.AGENT_TTY_GUARD_GUID
    yaml_file = tmp_path / "killswitches.yaml"
    yaml_file.write_text(
        "contract:\n"
        "  id: copilot-extensions.killswitch-table\n"
        "  version: 1\n"
        "subsystems:\n"
        "  dispatch:\n"
        "    roles: false\n"
        "tripped_guids:\n"
        f"  {guid_active}:\n"
        "    tripped: true\n"
        "    reason: 'incident #42'\n"
        f"  {guid_inactive_block}:\n"
        "    tripped: false\n"
        f"  {guid_inactive_flow}: {{tripped: false}}\n",
        encoding="utf-8",
    )
    env = {"COPILOT_EXTENSIONS_DURABLE_HOME": str(tmp_path)}
    assert ks.tripped("dispatch.roles.reviewer", environ=env) is True
    assert ks.tripped(guid_active, environ=env) is True
    assert ks.tripped(guid_inactive_block, environ=env) is False
    assert ks.tripped(guid_inactive_flow, environ=env) is False

    # 3: Shared lock path between killswitches.yaml and killSwitches/killswitch-table.json.
    fb = tmp_path / "killSwitches" / "killswitch-table.json"
    assert ks._shared_lock_file(yaml_file) == ks._shared_lock_file(fb)

    # 4 & 5: Corrupt table caches error snapshot without re-reading, refuses trip() & keyed reset(),
    # and recovers cleanly only on explicit `reset --all`.
    yaml_file.write_text("{corrupt-json", encoding="utf-8")
    from typing import Any

    open_calls = 0
    orig_open = Path.open

    def counting_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal open_calls
        if self == yaml_file:
            open_calls += 1
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", counting_open)
    assert ks.tripped(guid_active, environ=env) is False
    assert ks.tripped(guid_active, environ=env) is False
    assert open_calls == 1

    with pytest.raises(ValueError, match="refusing to overwrite"):
        ks.trip("hooks.pre_tool", environ=env)
    with pytest.raises(ValueError, match="refusing keyed reset"):
        ks.reset("hooks.pre_tool", environ=env)
    ks.reset(clear_all=True, environ=env)
    assert not yaml_file.exists()

    # 6: Primary `killSwitches/bootstrap-killswitch.json` (`active: false`) overrides root fallback (`active: true`).
    primary_boot = tmp_path / "killSwitches" / "bootstrap-killswitch.json"
    primary_boot.parent.mkdir(parents=True, exist_ok=True)
    primary_boot.write_text(json.dumps({"active": False}), encoding="utf-8")
    root_boot = tmp_path / "bootstrap-killswitch.json"
    root_boot.write_text(json.dumps({"active": True}), encoding="utf-8")
    assert ks.tripped("updates.auto", environ=env) is False
    eff = ks.status(environ=env)["effective_subsystems"]
    assert isinstance(eff, dict) and "updates.auto" not in eff

    # 7: Indentless block sequence (`tripped_guids:\n- <guid>`), unterminated flow rejection,
    # and human `status` error reporting on corrupt table (never claiming "All KillSwitches normal").
    yaml_file.write_text(
        f"version: 1\ntripped_guids:\n- {guid_active}\nsubsystems:\n  hooks.pre_tool: true\n",
        encoding="utf-8",
    )
    assert ks.tripped(guid_active, environ=env) is True
    assert ks.tripped("hooks.pre_tool", environ=env) is False

    yaml_file.write_text(
        f"version: 1\ntripped_guids:\n  {guid_inactive_flow}: {{tripped: false\n",
        encoding="utf-8",
    )
    assert ks.tripped(guid_inactive_flow, environ=env) is False
    assert ks.read_table(yaml_file, environ=env).error is not None

    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(tmp_path))
    monkeypatch.delenv("CE_KILLSWITCH_TABLE_FILE", raising=False)
    from io import StringIO
    from contextlib import redirect_stdout

    buf = StringIO()
    with redirect_stdout(buf):
        rc_err = wm_main.main(["killswitch", "status"])
    assert rc_err == 2
    assert "All KillSwitches normal" not in buf.getvalue()
    assert "table ERROR:" in buf.getvalue()
