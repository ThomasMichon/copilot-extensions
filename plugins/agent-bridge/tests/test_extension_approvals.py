"""Read-only extension-approval diagnosis for a waiting ACP session/new (copilot-cli#5640)."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge import __main__ as cli
from agent_bridge import extension_approvals as ea
from agent_bridge.models import PhasedTimeouts
from agent_bridge.session_start_cli import _launch_notice_watch


def _plugin(root: Path, name: str, extension: str, *, declared: bool = False) -> Path:
    folder = root / name
    (folder / "extensions" / extension).mkdir(parents=True)
    (folder / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    (folder / "extensions" / extension / "extension.mjs").write_text("", encoding="utf-8")
    if declared:
        (folder / "extensions" / extension / "extension.json").write_text("{}", encoding="utf-8")
    return folder


def _layout(tmp_path: Path) -> tuple[Path, Path, Path, list[str]]:
    """A main checkout, a linked worktree, a Copilot home and a launch argv."""
    main = tmp_path / "repo"
    (main / ".git" / "worktrees" / "wt").mkdir(parents=True)
    (main / ".git" / "worktrees" / "wt" / "commondir").write_text("../..\n", encoding="utf-8")
    worktree = tmp_path / "repo.worktrees" / "wt"
    (worktree / "src").mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'wt'}\n", encoding="utf-8")
    plugins = tmp_path / "plugins"
    staged = _plugin(plugins, "alpha", "alpha")
    approved = _plugin(plugins, "beta", "beta")
    declared = _plugin(plugins, "gamma", "gamma", declared=True)
    home = tmp_path / "copilot-home"
    home.mkdir()
    installed_on = _plugin(tmp_path / "installed", "delta", "delta")
    installed_off = _plugin(tmp_path / "installed", "omega", "omega")
    (home / "config.json").write_text(json.dumps({"installedPlugins": [
        {"name": "delta", "enabled": True, "cache_path": str(installed_on)},
        {"name": "omega", "enabled": False, "cache_path": str(installed_off)},
    ]}), encoding="utf-8")
    (home / "permissions-config.json").write_text(json.dumps({"locations": {
        str(main): {"tool_approvals": [
            {"kind": "extension-launch", "extensionName": "plugin:beta:beta"},
            {"kind": "extension-permission-access", "extensionName": "plugin:delta:delta"},
        ]},
        str(worktree): {"tool_approvals": [
            {"kind": "extension-launch", "extensionName": "plugin:alpha:alpha"},
        ]},
    }}), encoding="utf-8")
    argv = ["copilot", "--acp", "--plugin-dir", str(staged), f"--plugin-dir={approved}",
            "--plugin-dir", str(declared)]
    return main, worktree, home, argv


def test_names_unapproved_session_start_extensions_for_main_repo_root(tmp_path: Path) -> None:
    main, worktree, home, argv = _layout(tmp_path)
    before = (home / "permissions-config.json").read_bytes()

    message = ea.diagnose(argv, worktree / "src", {"COPILOT_HOME": str(home)})

    assert message is not None
    # A worktree-level approval does not count; only the main repo root does.
    assert "plugin:alpha:alpha, plugin:delta:delta" in message
    assert "beta" not in message and "gamma" not in message and "omega" not in message
    assert str(main) in message and ea.ISSUE_URL in message
    assert "never grants" in message
    assert (home / "permissions-config.json").read_bytes() == before


def test_no_diagnosis_when_all_approved_or_outside_a_repo(tmp_path: Path) -> None:
    main, worktree, home, argv = _layout(tmp_path)
    config = json.loads((home / "permissions-config.json").read_text(encoding="utf-8"))
    config["locations"][str(main)]["tool_approvals"] += [
        {"kind": "extension-launch", "extensionName": "plugin:alpha:alpha"},
        {"kind": "extension-launch", "extensionName": "plugin:delta:delta"},
    ]
    (home / "permissions-config.json").write_text(json.dumps(config), encoding="utf-8")
    env = {"COPILOT_HOME": str(home)}

    assert ea.diagnose(argv, worktree, env) is None
    outside = tmp_path / "outside"
    outside.mkdir()
    assert ea.diagnose(argv, outside, env) is None
    assert ea.main_repo_root(main) == main


def test_missing_permissions_file_reports_every_extension(tmp_path: Path) -> None:
    _, worktree, home, argv = _layout(tmp_path)
    (home / "permissions-config.json").unlink()

    message = ea.diagnose(argv, worktree, {"COPILOT_HOME": str(home)})

    assert message is not None and "plugin:beta:beta" in message


def test_notify_after_publishes_once_after_delay_and_zero_disables(tmp_path: Path) -> None:
    _, worktree, home, argv = _layout(tmp_path)
    env = {"COPILOT_HOME": str(home)}
    published: list[str] = []

    asyncio.run(ea.notify_after(0.01, argv, worktree, env, published.append))
    asyncio.run(ea.notify_after(0, argv, worktree, env, published.append))

    assert len(published) == 1 and "plugin:alpha:alpha" in published[0]


def test_notice_default_keeps_session_new_timeout() -> None:
    timeouts = PhasedTimeouts()
    assert timeouts.session_new == 1200.0
    assert 0 < timeouts.session_new_notice < timeouts.session_new


def test_create_prints_launch_notice_once_while_waiting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_phased_timeouts", lambda: SimpleNamespace(session_new_notice=0.01))
    client = SimpleNamespace(list_sessions=lambda: [
        {"session_id": "other", "caller_id": "someone-else", "launch_notice": "not mine"},
        {"session_id": "s1", "caller_id": "me", "launch_notice": "Probable cause: X"},
    ])

    with _launch_notice_watch(client, "agent", "me"):
        time.sleep(0.3)

    err = capsys.readouterr().err
    assert err.count("Probable cause: X") == 1
    assert "s1" in err and "not mine" not in err


@pytest.mark.asyncio
async def test_local_session_new_wait_publishes_notice_and_timeout_names_cause(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, permitted_provider_hosting: AsyncMock,
) -> None:
    from agent_bridge.connect import ConnectError, ConnectTracker
    from agent_bridge.db import Database
    from agent_bridge.session_manager import SessionManager
    from agent_bridge.transport import SpawnTarget

    _, worktree, home, argv = _layout(tmp_path)
    db = Database(tmp_path / "sessions.db")
    manager = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    manager._timeouts = PhasedTimeouts(session_new=0.5, session_new_notice=0.05)
    owner = SimpleNamespace(launch_notice=None)
    monkeypatch.setattr(manager, "get_session", lambda _sid: owner)
    seen: list[str | None] = []

    async def hang(**_kwargs: Any) -> None:
        await asyncio.sleep(0.3)
        seen.append(owner.launch_notice)
        await asyncio.sleep(5)

    acp_client = SimpleNamespace(
        mark_transport_lost=lambda *args: None, mark_host_child_exited=lambda *args: None,
        start_streams=AsyncMock(), new_session=hang, load_session=AsyncMock(),
    )
    sock = SimpleNamespace(
        attach=AsyncMock(return_value=SimpleNamespace(preference_receipt=None)),
        terminate=AsyncMock(), close=AsyncMock(),
    )
    streams = SimpleNamespace(
        aclose=AsyncMock(), reader=object(), writer=object(), child_exit_code=None,
        on_transport_lost=None, on_child_exit=None,
    )
    spawned = SimpleNamespace(nonce="n", local_port=1, child_pid=123, boundary="local", aclose=AsyncMock())
    spawner = SimpleNamespace(
        boundary="local", spawn=AsyncMock(return_value=spawned),
        abort_spawned=AsyncMock(return_value=True),
    )
    prepared = SimpleNamespace(
        resolve=lambda _target, _sid: (argv, str(worktree), {"COPILOT_HOME": str(home)}),
    )
    events: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        "agent_bridge.session_host.client.SessionHostClient.connect", AsyncMock(return_value=sock),
    )
    monkeypatch.setattr(
        "agent_bridge.session_host.acp_adapter.open_acp_streams", AsyncMock(return_value=streams),
    )
    monkeypatch.setattr("agent_bridge.local_static_preparation.prepare_for_launch", AsyncMock())
    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", MagicMock(return_value=acp_client))
    try:
        with pytest.raises(ConnectError) as raised:
            await manager._connect_via_session_host(
                SpawnTarget(type="local", cwd=str(worktree)),
                tracker=ConnectTracker(lambda *args: None, session_id="new"),
                session_id="new", on_acp_event=lambda kind, data: events.append((kind, data)),
                permission_callback=None, spawner=spawner, prepared_local_launch=cast(Any, prepared),
            )
    finally:
        db.close()

    assert seen and seen[0] and "plugin:alpha:alpha" in seen[0]
    assert owner.launch_notice is None
    message = str(raised.value)
    assert "session/new 0.5s" in message and "Probable cause" in message and ea.ISSUE_URL in message
    timeout = next(data for kind, data in events if kind == "acp_launch_timeout")
    assert "plugin:delta:delta" in timeout["probable_cause"]
