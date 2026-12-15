"""Bounded process transport and cancellation cleanup, without child actors."""
import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from ssh_manager.config_sources import SSHConfig

from agent_ssh_service.native_receiver import PublicObserver


@pytest.mark.parametrize("mode", ["success", "failed", "oversized", "cancelled"])
def test_public_command_bounds_and_cleanup_are_kept_on_every_result(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from agent_ssh import gateway_native
    from ssh_manager import process, proxy

    events: list[tuple[Any, ...]] = []
    stderr_waiting, release = asyncio.Event(), asyncio.Event()
    if mode == "oversized":
        monkeypatch.setattr(gateway_native, "MAX_BYTES", 32)

    async def wait() -> int:
        if mode == "cancelled":
            stderr_waiting.set()
            await release.wait()
        return 2 if mode == "failed" else 0

    child: SimpleNamespace | None = None

    async def spawn(*args: Any, **kwargs: Any) -> SimpleNamespace:
        nonlocal child
        events.append(("spawn", args))
        assert kwargs["stdin"] == asyncio.subprocess.DEVNULL
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_data(b"x" * 33 if mode == "oversized" else b'{"public":true}')
        stdout.feed_eof()
        stderr.feed_eof()
        child = SimpleNamespace(stdout=stdout, stderr=stderr, wait=wait)
        return child

    async def terminate(actual: SimpleNamespace, *, grace: float) -> None:
        assert actual is child
        assert grace == 0
        events.append(("cleanup",))
        release.set()

    monkeypatch.setattr(proxy, "create_ssh_subprocess", spawn)
    monkeypatch.setattr(process, "terminate_ssh_process_tree", terminate)
    observer = PublicObserver(SSHConfig(host_alias="selected"), ["/fixed gateway/owner"], {})

    async def exercise() -> None:
        operation = asyncio.create_task(observer._call(("export-directory",)))
        if mode == "cancelled":
            await asyncio.wait_for(stderr_waiting.wait(), 2)
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation
        elif mode in ("failed", "oversized"):
            with pytest.raises(ValueError, match="command-unavailable|output-limit"):
                await operation
        else:
            assert await operation == b'{"public":true}'

    asyncio.run(exercise())
    assert events[0][0] == "spawn" and events[-1] == ("cleanup",)
    assert events[0][1][-1] == "'/fixed gateway/owner' export-directory"


@pytest.mark.parametrize("legacy_timeout", [False, True])
def test_probe_retirement_retries_original_cleanup_across_timeout_families(
    monkeypatch: pytest.MonkeyPatch, legacy_timeout: bool,
) -> None:
    from agent_ssh_service.native_receiver import _retire_probe
    from ssh_manager import process

    class LegacyTimeoutError(Exception):
        pass

    if legacy_timeout:
        monkeypatch.setattr(asyncio, "TimeoutError", LegacyTimeoutError)
    failure = LegacyTimeoutError() if legacy_timeout else TimeoutError()

    async def exercise() -> None:
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_eof()
        stderr.feed_eof()
        child = cast(asyncio.subprocess.Process, SimpleNamespace(
            stdout=stdout, stderr=stderr, wait=AsyncMock(return_value=0),
        ))
        cleanup = AsyncMock(side_effect=[failure, None])
        process.register_process_cleanup(child, cleanup)
        terminate = AsyncMock()
        monkeypatch.setattr(process, "terminate_ssh_process_tree", terminate)
        await _retire_probe(child, [])
        assert cleanup.await_count == 2
        terminate.assert_awaited_once_with(child, grace=0)
        assert id(child) not in process._CLEANUPS

    asyncio.run(exercise())


def test_probe_retirement_settles_on_broken_pipe_reader_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pipe-read OSError like BrokenPipeError during probe retirement joins both readers and settles."""
    from agent_ssh_service.native_receiver import _retire_probe
    from ssh_manager import process

    stdout_called = False
    stderr_chunks = [b"tail", b""]
    stderr_done = False

    class _ErrorStream:
        async def read(self, _n: int = -1) -> bytes:
            nonlocal stdout_called
            stdout_called = True
            raise BrokenPipeError("broken stdout pipe")

    class _SlowEOFStream:
        async def read(self, _n: int = -1) -> bytes:
            nonlocal stderr_done
            await asyncio.sleep(0)
            chunk = stderr_chunks.pop(0) if stderr_chunks else b""
            if not chunk:
                stderr_done = True
            return chunk

    async def exercise() -> None:
        wait = AsyncMock(return_value=0)
        child = cast(asyncio.subprocess.Process, SimpleNamespace(
            stdout=_ErrorStream(), stderr=_SlowEOFStream(), wait=wait,
        ))
        cleanup = AsyncMock()
        process.register_process_cleanup(child, cleanup)
        terminate = AsyncMock()
        monkeypatch.setattr(process, "terminate_ssh_process_tree", terminate)
        await asyncio.wait_for(_retire_probe(child, []), timeout=3.0)
        assert stdout_called
        assert stderr_done
        terminate.assert_awaited_once_with(child, grace=0)
        cleanup.assert_awaited_once()
        wait.assert_awaited_once()
        assert id(child) not in process._CLEANUPS

    asyncio.run(exercise())
