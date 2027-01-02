import asyncio
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest

from ssh_manager import manager as module
from ssh_manager.config_sources import SSHConfig
from ssh_manager.connection_info import ConnectionInfo
from ssh_manager.platform import MultiplexMode, PlatformInfo


class Process:
    pid: int
    communicate: Callable[..., Awaitable[tuple[bytes, bytes]]]

    def __init__(self) -> None:
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdin = None
        self.returncode: int | None = None

    async def wait(self) -> int:
        self.returncode = 0
        return 0


def manager(
    monkeypatch: pytest.MonkeyPatch, process: Process,
) -> tuple[module.ConnectionManager, ConnectionInfo]:
    item = module.ConnectionManager.__new__(module.ConnectionManager)
    info = ConnectionInfo(
        host="fixture-alias", config=SSHConfig(host_alias="fixture-alias"),
        socket_path=Path("unused-fixture-socket"), master_process=None,
        platform=PlatformInfo(MultiplexMode.CONTROL_MASTER, Path("unused-fixture-root"), 108), env={},
    )
    item._connections = {"fixture-alias": info}
    monkeypatch.setattr(item, "_mux_ssh_args", lambda info: [])

    async def spawn(*args: object, **kwargs: object) -> Process:
        return process

    monkeypatch.setattr(module, "create_ssh_subprocess", spawn)
    return item, info


@pytest.mark.asyncio
async def test_existing_exec_boundary_forwards_output_before_command_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = Process()
    item, info = manager(monkeypatch, process)
    received = asyncio.Event()
    updates: list[tuple[str, bytes]] = []

    def output(name: str, chunk: bytes) -> None:
        updates.append((name, chunk))
        received.set()

    operation = asyncio.create_task(item.exec_command(
        "fixture-alias", "fixture resolve", on_output=output,
    ))
    process.stderr.feed_data(b"[launch] instruction synchronization: starting\n")
    await asyncio.wait_for(received.wait(), timeout=2)
    assert not operation.done()
    assert cast(asyncio.subprocess.Process, process) in info.child_processes
    assert updates == [("stderr", b"[launch] instruction synchronization: starting\n")]
    process.stdout.feed_data(b'{"worktree":"same"}\n')
    process.stdout.feed_eof()
    process.stderr.feed_eof()
    result = await operation
    assert result.stdout == '{"worktree":"same"}'
    assert result.stderr == "[launch] instruction synchronization: starting"
    assert result.exit_code == 0
    assert result.timed_out is False
    assert info.child_processes == []


@pytest.mark.asyncio
async def test_callback_failure_preserves_error_and_owned_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = Process()
    item, info = manager(monkeypatch, process)
    terminated: list[Process] = []

    async def terminate(child: Process, **_kwargs: object) -> None:
        terminated.append(child)
        child.returncode = -1
        child.stdout.feed_eof()
        child.stderr.feed_eof()

    monkeypatch.setattr(module, "_terminate_process_tree", terminate)
    error = ValueError("progress observer failed")

    def output(*args: object) -> None:
        raise error

    process.stderr.feed_data(b"target update")
    with pytest.raises(ValueError) as raised:
        await item.exec_command("fixture-alias", "fixture resolve", on_output=output)
    assert raised.value is error
    assert terminated == [process]
    assert info.child_processes == []


@pytest.mark.asyncio
async def test_command_timeout_joins_cleanup_when_the_outer_caller_cancels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ssh_manager.process as process_module

    process = Process()
    process.pid = 12345
    process.communicate = AsyncMock(side_effect=asyncio.TimeoutError)
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait() -> int:
        entered.set()
        await release.wait()
        process.returncode = -1
        return -1

    monkeypatch.setattr(process, "wait", wait)
    item, info = manager(monkeypatch, process)
    monkeypatch.setattr(process_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(subprocess, "run", Mock())
    operation = asyncio.create_task(item.exec_command("fixture-alias", "fixture resolve"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        operation.cancel()
        await asyncio.sleep(0)
        assert not operation.done()
        assert cast(asyncio.subprocess.Process, process) in info.child_processes
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await operation
    assert process.returncode is not None
    assert info.child_processes == []


@pytest.mark.asyncio
async def test_unconfirmed_cancel_cleanup_retains_the_original_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = Process()
    process.communicate = AsyncMock(side_effect=asyncio.CancelledError)
    item, info = manager(monkeypatch, process)
    monkeypatch.setattr(module, "_terminate_process_tree", AsyncMock())

    with pytest.raises(asyncio.CancelledError):
        await item.exec_command("fixture-alias", "fixture resolve")
    assert cast(asyncio.subprocess.Process, process) in info.child_processes
