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

    assert wm_main.main(["killswitch", "trip", killswitch_cli.AGENT_TTY_GUARD_GUID, "--reason", "test revert", "--json"]) == 0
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
    wm_main.main(["killswitch", "trip", killswitch_cli.AGENT_TTY_GUARD_GUID, "--reason", "emergency revert"])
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
        f"  - \"{killswitch_cli.AGENT_TTY_GUARD_GUID}\"\n",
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

