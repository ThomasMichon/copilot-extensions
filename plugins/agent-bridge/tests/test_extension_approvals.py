"""Read-only extension-approval diagnosis for a waiting ACP session/new (copilot-cli#5640)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge import __main__ as cli
from agent_bridge import extension_approvals as ea
from agent_bridge.models import PhasedTimeouts
from agent_bridge import session_start_cli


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
    assert "never grants" in message and "retry" not in message
    assert (home / "permissions-config.json").read_bytes() == before


def test_worktree_native_envelope_and_commented_config_are_read(tmp_path: Path) -> None:
    """Windows Worktrees launches carry the prepared plugin dirs inside -NativeArgumentsJson."""
    _, worktree, home, _ = _layout(tmp_path)
    staged = _plugin(tmp_path / "staged", "staged-only", "hook")
    envelope = json.dumps({"args": ["--acp", "--stdio", "--plugin-dir", str(staged)], "extra": 1})
    argv = ["pwsh", "-NoProfile", "-File", "default-setup.ps1", "-NativeArgumentsJson", envelope]
    config = (home / "config.json").read_text(encoding="utf-8")
    (home / "config.json").write_text("// Managed by Copilot\n// do not edit\n" + config, encoding="utf-8")

    message = ea.diagnose(argv, worktree, {"COPILOT_HOME": str(home)})

    assert message is not None
    assert "plugin:staged-only:hook" in message and "plugin:delta:delta" in message
    assert "plugin:alpha" not in message


def test_relative_plugin_dir_uses_launch_dir_and_claude_manifest_name(tmp_path: Path) -> None:
    _, worktree, home, _ = _layout(tmp_path)
    launch = tmp_path / "launch"
    folder = launch / "rel" / "folder-name"
    (folder / "extensions" / "ext").mkdir(parents=True)
    (folder / "extensions" / "ext" / "extension.mjs").write_text("", encoding="utf-8")
    (folder / ".claude-plugin").mkdir()
    (folder / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "declared"}), encoding="utf-8")
    argv = ["copilot", "--acp", "--plugin-dir", str(Path("rel") / "folder-name")]
    env = {"COPILOT_HOME": str(home)}

    message = ea.diagnose(argv, worktree, env, launch)

    assert message is not None and "plugin:declared:ext" in message
    assert "plugin:folder-name" not in message
    assert "plugin:declared" not in (ea.diagnose(argv, worktree, env) or "")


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

    def probe() -> str | None:
        return ea.diagnose(argv, worktree, env)

    asyncio.run(ea.notify_after(0.01, probe, published.append))
    asyncio.run(ea.notify_after(0, probe, published.append))

    assert len(published) == 1 and "plugin:alpha:alpha" in published[0]


def test_notice_default_keeps_session_new_timeout() -> None:
    timeouts = PhasedTimeouts()
    assert timeouts.session_new == 1200.0
    assert 0 < timeouts.session_new_notice < timeouts.session_new


_CREATED = {"session_id": "s1", "creation": {
    "status": "complete", "native_session_id": "n1", "turn_index": 0,
    "worktree": {"id": "wt", "path": "p"},
}}


def _slow_start(**_kwargs: Any) -> dict[str, Any]:
    time.sleep(0.3)
    return _CREATED


def _assert_generic_hint(err: str) -> None:
    assert err.count("[!] Still waiting for Copilot to start the session") == 1
    assert ea.ISSUE_URL in err and "agent-bridge status <session>" in err
    assert "plugin:" not in err and "Probable cause" not in err


@pytest.fixture
def cli_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_phased_timeouts", lambda: SimpleNamespace(
        session_new_notice=0.01, session_start=1.0, codespace_boot=1.0,
    ))
    monkeypatch.setattr(cli, "_get_caller_session_id", lambda: None)
    monkeypatch.setattr(cli, "_worktrees_get", lambda _key: None)
    monkeypatch.setattr(cli, "_startup_request_timeout", lambda: 60.0)
    monkeypatch.setattr(cli, "_wait_for_idle", lambda *_args, **_kw: None)
    monkeypatch.setattr(cli, "_connection_identity", lambda _client, sid: {"session_id": sid})


def test_plain_create_prints_one_generic_hint_after_the_threshold(
    cli_fakes: None, capsys: pytest.CaptureFixture[str],
) -> None:
    client = SimpleNamespace(start_session=_slow_start)
    sid = session_start_cli._start_agent_session(
        client, "agent", force_new=True,
        sender_preference=session_start_cli._SenderPreference("agent", None),
        caller_context=session_start_cli._CallerContext("agent", "me", None, None),
    )
    assert sid == "s1"
    _assert_generic_hint(capsys.readouterr().err)


def test_keyed_create_prints_generic_hint_on_stderr_and_keeps_json_stdout(
    cli_fakes: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge import session_targeting_cli, workspace_creation_cli

    monkeypatch.setattr(session_targeting_cli, "_hold_protocol_floor", lambda *_args: None)
    monkeypatch.setattr(session_targeting_cli, "_resolve_prompt", lambda *_args, **_kw: None)
    monkeypatch.setattr(session_targeting_cli, "_companion_seed_prompt", lambda prompt: prompt)
    monkeypatch.setattr(session_start_cli, "_read_agent_inventory", lambda _client: [])
    monkeypatch.setattr(session_start_cli, "_prepare_sender_preference",
                        lambda *_args, **_kw: SimpleNamespace(project=None))
    client = SimpleNamespace(
        start_session=_slow_start, get_session=lambda _sid: {"status": "idle", "turn_count": 0},
    )
    args = SimpleNamespace(
        target="agent", worktree_id="wt", creation_key="key", json=True, session_id_file=None,
        provider_instance=False, min_daemon_protocol=None, target_dir=None, charter=None,
        model=None, effort=None,
    )
    workspace_creation_cli.create(cast(Any, args), client, caller_id="me")

    out = capsys.readouterr()
    assert json.loads(out.out)["session_id"] == "s1"
    _assert_generic_hint(out.err)


def test_fast_create_prints_no_hint(cli_fakes: None, capsys: pytest.CaptureFixture[str]) -> None:
    with session_start_cli._launch_wait_hint():
        pass
    time.sleep(0.05)
    assert capsys.readouterr().err == ""

@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["new", "load", "stalled-scan"])
async def test_only_local_session_new_wait_publishes_notice_and_names_timeout_cause(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, permitted_provider_hosting: AsyncMock,
    branch: str,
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
    release = threading.Event()
    if branch == "stalled-scan":  # a plugin-dir scan that outlives the session/new timeout
        monkeypatch.setattr(ea, "diagnose", lambda *_args: release.wait(30) and None)

    async def hang(**_kwargs: Any) -> None:
        await asyncio.sleep(0.3)
        seen.append(owner.launch_notice)
        await asyncio.sleep(5)

    acp_client = SimpleNamespace(
        mark_transport_lost=lambda *args: None, mark_host_child_exited=lambda *args: None,
        start_streams=AsyncMock(), new_session=hang, load_session=hang,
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
    started = time.monotonic()
    try:
        with pytest.raises(ConnectError) as raised:
            await manager._connect_via_session_host(
                SpawnTarget(type="local", cwd=str(worktree)),
                tracker=ConnectTracker(lambda *args: None, session_id="new"),
                session_id="new", on_acp_event=lambda kind, data: events.append((kind, data)),
                permission_callback=None, spawner=spawner, prepared_local_launch=cast(Any, prepared),
                load_session_id="native-1" if branch == "load" else None,
            )
    finally:
        elapsed = time.monotonic() - started
        release.set()
        db.close()

    assert owner.launch_notice is None
    message = str(raised.value)
    timeout = next(data for kind, data in events if kind == "acp_launch_timeout")
    if branch != "new":
        # The timeout path never rescans: it reports, rolls back and returns on time.
        assert seen == [None] and "Probable cause" not in message
        assert timeout["probable_cause"] is None and elapsed < 5
        sock.terminate.assert_awaited_once()  # existing local rollback still runs
        streams.aclose.assert_awaited_once()
        spawned.aclose.assert_awaited_once()
        return
    assert seen and seen[0] and "plugin:alpha:alpha" in seen[0]
    assert "session/new 0.5s" in message and "Probable cause" in message and ea.ISSUE_URL in message
    assert "plugin:delta:delta" in timeout["probable_cause"]
