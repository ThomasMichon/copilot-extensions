"""Final CodeSpace arguments and launch-private environment custody."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_procutil import no_window_flags

from agent_bridge.session_host.codespace_launch import (
    ENVIRONMENT_PROGRAM, PrivateChildEnvironment, apply_child_settings,
    with_private_child_settings,
)
from agent_bridge.session_host.spawner import build_remote_launch
from agent_bridge.session_manager import SessionManager
from agent_bridge.transport import SpawnTarget


class Transport:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self.payloads: list[bytes] = []
        self.actions: list[str] = []
        self.failure = False

    async def run(
        self, command: str, *, timeout: float = 60.0, input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        logging.getLogger("synthetic-ssh").debug("exec_command: %s", command)
        self.commands.append(command)
        action = shlex.split(command)[5]
        self.actions.append(action)
        if input_bytes is not None:
            self.payloads.append(input_bytes)
        return (1, "untrusted-output", "untrusted-error") if self.failure else (0, "", "")


def test_settings_are_literal_ordered_and_do_not_accumulate() -> None:
    prepared = ["bash", "-lc", "export RELAY_READY=1; copilot --acp --agent provider-default --plugin-dir='/prepared plugins'"]
    arguments = ["--agent", "session agent; $(false)", "--plugin-dir", "/session's plugins", ""]
    before = list(prepared)
    for _ in range(2):
        result = apply_child_settings(prepared, arguments)
        assert result[:2] == ["bash", "-lc"]
        assert shlex.split(result[-1].split("; ", 1)[1]) == [
            "copilot", "--acp", "--agent", "provider-default",
            "--plugin-dir=/prepared plugins", *arguments,
        ]
    assert prepared == before


def test_absent_settings_preserve_provider_command() -> None:
    prepared = ["bash", "-lc", "copilot --acp"]
    assert apply_child_settings(prepared, ()) == prepared


@pytest.mark.asyncio
@pytest.mark.parametrize("environment", [{"": "x"}, {"BAD=KEY": "x"}, {"BAD\0KEY": "x"}, {"KEY": "x\0"}])
async def test_invalid_environment_is_rejected(environment: dict[str, str]) -> None:
    transport = Transport()
    owner = PrivateChildEnvironment(transport, environment)
    with pytest.raises(ValueError, match="Invalid CodeSpace child environment"):
        await owner.prepare(["bash", "-lc", "copilot --acp"])
    await owner.cleanup()
    assert transport.actions == []


def test_unknown_prepared_command_is_not_rewritten() -> None:
    with pytest.raises(ValueError, match="child login shell"):
        apply_child_settings(["opaque-wrapper", "copilot"], ["--agent", "sample"])


@pytest.mark.asyncio
@pytest.mark.parametrize("load_session_id", [None, "retained-native-session"])
async def test_fresh_and_replacement_connection_keep_private_session_settings(
    session_manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
    permitted_provider_hosting: Any, load_session_id: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("CONTROLLER_ONLY", "must-not-cross-boundary")
    secret = "private-environment-canary; $(false)\nnext"
    target = SpawnTarget(type="command", env={
        "SESSION_SETTING": secret, "EMPTY": "", "AGENT_BRIDGE_SESSION_ID": "not-the-owner",
    }, copilot_args=["--agent", "session's agent; $(false)"],
        codespace={"name": "synthetic", "repo": "example/project"})
    before = target.to_json()
    prepared = ["bash", "-lc", "export RELAY_READY=1; copilot --acp --agent provider-default"]
    transport = Transport()
    spawner = MagicMock()
    spawner.boundary = "codespace"
    spawner.transport = transport
    preparation = AsyncMock(return_value=prepared)
    spawner.prepare_child = preparation
    captured: list[list[str]] = []

    async def spawn(argv: list[str], **kwargs: Any) -> None:
        captured.append(await spawner.prepare_child(argv))
        assert kwargs["env"]["AGENT_BRIDGE_SESSION_ID"] == "owning-session"
        # A second preparation never stages another payload or repeats arguments.
        assert await spawner.prepare_child(argv) == captured[0]
        raise RuntimeError("recorded-before-host-launch")

    spawner.spawn = spawn
    with pytest.raises(RuntimeError, match="recorded-before-host-launch"):
        await session_manager._connect_via_session_host(
            target, tracker=MagicMock(), session_id="owning-session",
            on_acp_event=lambda *a: None, permission_callback=None,
            spawner=spawner, remote_child_argv=["bash", "-lc", "stale-provider-command"],
            remote_cwd="/workspaces/project", load_session_id=load_session_id,
        )
    assert preparation.await_count == 2
    assert captured[0][7:] == apply_child_settings(prepared, target.copilot_args)
    assert json.loads(transport.payloads[0]) == {
        "SESSION_SETTING": secret, "EMPTY": "", "AGENT_BRIDGE_SESSION_ID": "owning-session",
    }
    assert transport.actions == ["write", "cleanup"]
    command = build_remote_launch("/host.pyz", "/host.json", "/host.log", captured[0])
    assert secret not in command and secret not in caplog.text
    assert "must-not-cross-boundary" not in transport.payloads[0].decode()
    assert target.to_json() == before
    assert spawner.prepare_child is preparation


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "handshake-failure", "stage-failure"])
async def test_payload_cleanup_spans_complete_handshake_without_echoing_errors(
    outcome: str, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    transport = Transport()
    transport.failure = outcome == "stage-failure"
    spawner = MagicMock(boundary="codespace", transport=transport)
    spawner.prepare_child = AsyncMock(return_value=["bash", "-lc", "copilot --acp"])
    target = SpawnTarget(type="command", env={"KEY": "untrusted-error"})

    @with_private_child_settings
    async def connect(manager: Any, target: SpawnTarget, **kwargs: Any) -> str:
        await spawner.prepare_child([])
        assert transport.actions == ["write"]
        if outcome == "handshake-failure":
            raise RuntimeError("handshake failed")
        return "attached"

    if outcome == "success":
        assert await connect(None, target, spawner=spawner, session_id="session") == "attached"
    else:
        with pytest.raises(RuntimeError) as failure:
            await connect(None, target, spawner=spawner, session_id="session")
        assert "untrusted-error" not in str(failure.value)
    assert transport.actions == ["write", "cleanup"]
    assert "untrusted-error" not in caplog.text


@pytest.mark.asyncio
async def test_cancellation_settles_stage_before_private_cleanup() -> None:
    started, release = asyncio.Event(), asyncio.Event()
    transport = Transport()

    class DelayedTransport(Transport):
        async def run(
            self, command: str, *, timeout: float = 60.0, input_bytes: bytes | None = None,
        ) -> tuple[int, str, str]:
            if input_bytes is not None:
                started.set()
                await release.wait()
            return await transport.run(command, timeout=timeout, input_bytes=input_bytes)

    spawner = MagicMock(boundary="codespace", transport=DelayedTransport())
    spawner.prepare_child = AsyncMock(return_value=["bash", "-lc", "copilot --acp"])

    @with_private_child_settings
    async def connect(manager: Any, target: SpawnTarget, **kwargs: Any) -> None:
        await spawner.prepare_child([])

    task = asyncio.create_task(connect(None, SpawnTarget(type="command"), spawner=spawner, session_id="session"))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert transport.actions == []
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert transport.actions == ["write", "cleanup"]


@pytest.mark.asyncio
async def test_non_codespace_preparation_is_not_rewritten() -> None:
    transport = Transport()
    spawner = MagicMock(boundary="container", transport=transport)
    prepared = ["container-preference-marker", "provider-command"]
    spawner.prepare_child = AsyncMock(return_value=prepared)

    @with_private_child_settings
    async def connect(manager: Any, target: SpawnTarget, **kwargs: Any) -> list[str]:
        result: list[str] = await spawner.prepare_child([])
        return result

    assert await connect(None, SpawnTarget(type="command"), spawner=spawner) == prepared
    assert transport.actions == []


@pytest.mark.skipif(os.name != "posix", reason="requires native POSIX uid/mode/exec semantics")
@pytest.mark.parametrize("failure", [None, "invalid-json", "unsafe-mode", "exec-failure"])
def test_native_private_payload_is_consumed_and_cleaned(
    tmp_path: Path, failure: str | None,
) -> None:
    token = "0123456789abcdef0123456789abcdef"
    secret = "native-private-canary; $(false)\nnext"
    environment = {**os.environ, "HOME": str(tmp_path)}
    program = [sys.executable, "-I", "-S", "-c", ENVIRONMENT_PROGRAM]
    payload = json.dumps({"PRIVATE_SETTING": secret}).encode()
    result = subprocess.run([*program, "write", token], input=payload, env=environment,
                            capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    directory = tmp_path / (".agent-bridge-child-env-" + token)
    path = directory / "environment.json"
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    if failure == "invalid-json":
        path.write_text("invalid", encoding="utf-8")
    if failure == "unsafe-mode":
        path.chmod(0o644)
    child = [sys.executable, "-c", "import os,pathlib; assert not pathlib.Path(os.environ['HOME'], '.agent-bridge-child-env-' + '0123456789abcdef0123456789abcdef').exists(); print(os.environ['PRIVATE_SETTING'])"]
    if failure == "exec-failure":
        child = ["/nonexistent-executable"]
    result = subprocess.run([*program, "consume", token, *child], env=environment,
                            capture_output=True, timeout=10)
    if failure is None:
        assert result.returncode == 0 and result.stdout.decode().rstrip("\n") == secret
    else:
        assert result.returncode != 0 and secret not in result.stderr.decode()
    result = subprocess.run([*program, "cleanup", token], env=environment,
                            capture_output=True, timeout=10)
    assert result.returncode == 0 and not directory.exists()


@pytest.mark.skipif(os.name != "posix", reason="requires native POSIX uid/mode/exec semantics")
def test_native_consumer_rejects_symlink_without_reading_or_removing_target(tmp_path: Path) -> None:
    token = "0123456789abcdef0123456789abcdef"
    environment = {**os.environ, "HOME": str(tmp_path)}
    program = [sys.executable, "-I", "-S", "-c", ENVIRONMENT_PROGRAM]
    directory = tmp_path / (".agent-bridge-child-env-" + token)
    directory.mkdir(mode=0o700)
    outside = tmp_path / "other-owner-data"
    outside.write_text("private-canary", encoding="utf-8")
    (directory / "environment.json").symlink_to(outside)
    result = subprocess.run([*program, "consume", token, "/nonexistent-executable"],
                            env=environment, capture_output=True, timeout=10)
    assert result.returncode != 0 and b"private-canary" not in result.stderr
    result = subprocess.run([*program, "cleanup", token], env=environment,
                            capture_output=True, timeout=10)
    assert result.returncode == 0 and not directory.exists()
    assert outside.read_text(encoding="utf-8") == "private-canary"


def test_final_arguments_round_trip_through_native_shell() -> None:
    bash = shutil.which("bash")
    if sys.platform == "win32":
        git = shutil.which("git")
        bash = str(Path(git).resolve().parent.parent / "bin" / "bash.exe") if git else None
    if not bash or not Path(bash).is_file():
        pytest.skip("requires native Bash")
    value = "space ' quote; $(printf injected)\nnext"
    prepared = ["bash", "-lc", "printf '%s\\0' --plugin-dir='/prepared plugins'"]
    child = apply_child_settings(prepared, ["--agent", value, ""])
    child[0:2] = [bash, "--noprofile", "--norc", "-c"]
    command = build_remote_launch("/host.pyz", "/host.json", "/host.log", child)
    words = shlex.split(shlex.split(command)[2])
    forwarded = words[words.index("--") + 1:words.index("</dev/null")]
    assert forwarded == child
    result = subprocess.run([bash, "--noprofile", "--norc", "-c", shlex.join(forwarded)],
                            capture_output=True, timeout=10, creationflags=no_window_flags())
    assert result.returncode == 0, result.stderr
    assert result.stdout.decode().split("\0") == ["--plugin-dir=/prepared plugins", "--agent", value, "", ""]
