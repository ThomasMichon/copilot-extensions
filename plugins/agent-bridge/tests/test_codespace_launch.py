"""Final CodeSpace child settings, after provider preparation and before spawn."""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_procutil import no_window_flags

from agent_bridge.session_host.codespace_launch import apply_child_settings
from agent_bridge.session_host.spawner import build_remote_launch
from agent_bridge.session_manager import SessionManager
from agent_bridge.transport import SpawnTarget


def test_settings_are_literal_ordered_and_do_not_accumulate() -> None:
    prepared = ["bash", "-lc", "export RELAY_READY=1; copilot --acp --agent provider-default --plugin-dir='/prepared plugins'"]
    arguments = ["--agent", "session agent; $(false)", "--plugin-dir", "/session's plugins", ""]
    environment = {"SESSION_SETTING": "space ' quote; $(false)\nnext", "EMPTY": "", "-OPTION": "literal"}
    before = list(prepared)
    for _ in range(2):
        result = apply_child_settings(prepared, arguments, environment)
        assert result[:5] == ["env", "--", *(f"{key}={value}" for key, value in environment.items())]
        assert result[5:7] == ["bash", "-lc"]
        assert shlex.split(result[-1].split("; ", 1)[1]) == [
            "copilot", "--acp", "--agent", "provider-default",
            "--plugin-dir=/prepared plugins", *arguments,
        ]
    assert prepared == before
    assert arguments[-1] == ""
    assert environment["EMPTY"] == ""


def test_absent_settings_preserve_provider_command() -> None:
    prepared = ["bash", "-lc", "copilot --acp"]
    assert apply_child_settings(prepared, (), {}) == prepared


@pytest.mark.parametrize("environment", [{"": "x"}, {"BAD=KEY": "x"}, {"BAD\0KEY": "x"}, {"KEY": "x\0"}])
def test_invalid_environment_is_rejected(environment: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="Invalid CodeSpace child environment"):
        apply_child_settings(["bash", "-lc", "copilot --acp"], (), environment)


def test_unknown_prepared_command_is_not_rewritten() -> None:
    with pytest.raises(ValueError, match="child login shell"):
        apply_child_settings(["opaque-wrapper", "copilot"], ["--agent", "sample"], {})


@pytest.mark.asyncio
@pytest.mark.parametrize("load_session_id", [None, "retained-native-session"])
async def test_fresh_and_replacement_connection_keep_final_session_settings(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
    permitted_provider_hosting: Any, load_session_id: str | None,
) -> None:
    monkeypatch.setenv("CONTROLLER_ONLY", "must-not-cross-boundary")
    target = SpawnTarget(type="command", env={
        "SESSION_SETTING": "request wins", "AGENT_BRIDGE_SESSION_ID": "not-the-owner",
    }, copilot_args=["--agent", "session's agent; $(false)"],
        codespace={"name": "synthetic", "repo": "example/project"})
    before = target.to_json()
    prepared = ["bash", "-lc", "export RELAY_READY=1; copilot --acp --agent provider-default"]
    spawner = MagicMock()
    spawner.boundary = "codespace"
    preparation = AsyncMock(return_value=prepared)
    spawner.prepare_child = preparation
    captured: list[list[str]] = []

    async def spawn(argv: list[str], **kwargs: Any) -> None:
        captured.append(await spawner.prepare_child(argv))
        assert kwargs["env"] == {
            "SESSION_SETTING": "request wins", "AGENT_BRIDGE_SESSION_ID": "owning-session",
        }
        raise RuntimeError("recorded-before-host-launch")

    spawner.spawn = spawn
    with pytest.raises(RuntimeError, match="recorded-before-host-launch"):
        await session_manager._connect_via_session_host(
            target, tracker=MagicMock(), session_id="owning-session",
            on_acp_event=lambda *a: None, permission_callback=None,
            spawner=spawner, remote_child_argv=["bash", "-lc", "stale-provider-command"],
            remote_cwd="/workspaces/project", load_session_id=load_session_id,
        )
    preparation.assert_awaited_once()
    assert captured == [apply_child_settings(prepared, target.copilot_args, {
        "SESSION_SETTING": "request wins", "AGENT_BRIDGE_SESSION_ID": "owning-session",
    })]
    assert target.to_json() == before


@pytest.mark.asyncio
async def test_container_preference_wrapper_is_not_rewritten(
    session_manager: SessionManager, permitted_provider_hosting: Any,
) -> None:
    target = SpawnTarget(type="command", codespace={"name": "synthetic", "repo": "example/project"})
    spawner = MagicMock()
    spawner.boundary = "container"
    prepared = ["bash", "-lc", "copilot --acp"]
    spawner.prepare_child = AsyncMock(return_value=prepared)

    async def spawn(argv: list[str], **kwargs: Any) -> None:
        assert await spawner.prepare_child(argv) == prepared
        raise RuntimeError("recorded-before-host-launch")

    spawner.spawn = spawn
    with pytest.raises(RuntimeError, match="recorded-before-host-launch"):
        await session_manager._connect_via_session_host(
            target, tracker=MagicMock(), session_id="owning-session",
            on_acp_event=lambda *a: None, permission_callback=None,
            spawner=spawner, remote_child_argv=prepared, remote_cwd="/workspaces/project",
        )


def test_final_child_settings_round_trip_through_native_shell() -> None:
    bash = shutil.which("bash")
    if sys.platform == "win32":
        git = shutil.which("git")
        bash = str(Path(git).resolve().parent.parent / "bin" / "bash.exe") if git else None
    if not bash or not Path(bash).is_file():
        pytest.skip("requires native Bash")
    value = "space ' quote; $(printf injected)\nnext"
    prepared = ["bash", "-lc", "export RELAY_READY=1; printf '%s\\0' \"$SESSION_SETTING\" --plugin-dir='/prepared plugins'"]
    child = apply_child_settings(prepared, ["--agent", value, ""], {"SESSION_SETTING": value})
    index = child.index("bash")
    child[index:index + 2] = [bash, "--noprofile", "--norc", "-c"]
    command = build_remote_launch("/host.pyz", "/host.json", "/host.log", child, nonce="host-nonce")
    words = shlex.split(shlex.split(command)[2])
    start = words.index("--") + 1
    forwarded = words[start:words.index("</dev/null")]
    assert forwarded == child
    assert not any(word.startswith("SESSION_SETTING=") for word in words[:start])
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", shlex.join(forwarded)],
        capture_output=True, timeout=10, creationflags=no_window_flags(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode().split("\0") == [
        value, "--plugin-dir=/prepared plugins", "--agent", value, "", "",
    ]
