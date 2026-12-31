import asyncio
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from ssh_manager import profile_probe, proxy


@pytest.fixture(autouse=True)
def synthetic_retirement(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        profile_probe, "_job_retirement",
        lambda: lambda job, timeout: job.terminate_and_wait(timeout),
    )


async def test_cancelled_spawn_is_joined_and_its_pipes_are_drained(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    process = SimpleNamespace(communicate=AsyncMock(return_value=(b"", b"")), wait=AsyncMock())
    job = Mock()

    async def spawn(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        await release.wait()
        return process, job

    monkeypatch.setattr(profile_probe, "spawn_in_kill_on_close_job", spawn)
    task = asyncio.create_task(profile_probe.capture(["selected-ssh", "-G"], timeout=15))
    try:
        await entered.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    job.terminate_and_wait.assert_called_once_with(2.0)
    process.communicate.assert_awaited_once()
    process.wait.assert_awaited_once()


async def test_unavailable_retirement_refuses_before_creating_a_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawn = AsyncMock()

    def unsupported() -> Any:
        raise RuntimeError("native retirement unavailable")

    monkeypatch.setattr(profile_probe, "_job_retirement", unsupported)
    monkeypatch.setattr(profile_probe, "spawn_in_kill_on_close_job", spawn)
    with pytest.raises(RuntimeError, match="native retirement unavailable"):
        await profile_probe.capture(["selected-ssh", "-G"], timeout=15)
    spawn.assert_not_called()


async def test_cleanup_refusal_retains_the_original_probe_through_repeated_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, finished = asyncio.Event(), asyncio.Event()
    recovering, release = threading.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    attempts: list[float] = []

    async def communicate() -> tuple[bytes, bytes]:
        entered.set()
        await finished.wait()
        return b"", b""

    def retire(timeout: float) -> None:
        attempts.append(timeout)
        if len(attempts) == 1:
            raise OSError("fixture cleanup unconfirmed")
        recovering.set()
        assert release.wait(3)
        loop.call_soon_threadsafe(finished.set)

    process = SimpleNamespace(communicate=communicate, wait=AsyncMock())
    job = SimpleNamespace(terminate_and_wait=retire)
    monkeypatch.setattr(
        profile_probe, "spawn_in_kill_on_close_job", AsyncMock(return_value=(process, job)),
    )
    task = asyncio.create_task(profile_probe.capture(["selected-ssh", "-G"], timeout=15))
    try:
        await entered.wait()
        task.cancel()
        assert await asyncio.to_thread(recovering.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        process.wait.assert_not_awaited()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert attempts == [2.0, 2.0] and finished.is_set()
    process.wait.assert_awaited_once()


async def test_probe_timeout_keeps_cleanup_joined(monkeypatch: pytest.MonkeyPatch) -> None:
    finished = asyncio.Event()
    loop = asyncio.get_running_loop()

    async def communicate() -> tuple[bytes, bytes]:
        await finished.wait()
        return b"", b""

    process = SimpleNamespace(communicate=communicate, wait=AsyncMock())
    job = Mock(terminate_and_wait=lambda _: loop.call_soon_threadsafe(finished.set))
    monkeypatch.setattr(
        profile_probe, "spawn_in_kill_on_close_job", AsyncMock(return_value=(process, job)),
    )
    with pytest.raises(subprocess.TimeoutExpired):
        await profile_probe.capture(["selected-ssh", "-G"], timeout=.01)
    assert finished.is_set()
    process.wait.assert_awaited_once()


async def test_cancellation_during_successful_cleanup_is_not_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, release = threading.Event(), threading.Event()
    process = SimpleNamespace(
        returncode=0, communicate=AsyncMock(return_value=(b"resolved", b"")), wait=AsyncMock(),
    )

    def retire(timeout: float) -> None:
        entered.set()
        assert release.wait(3)

    monkeypatch.setattr(
        profile_probe, "spawn_in_kill_on_close_job",
        AsyncMock(return_value=(process, SimpleNamespace(terminate_and_wait=retire))),
    )
    task = asyncio.create_task(profile_probe.capture(["selected-ssh", "-G"], timeout=15))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    process.wait.assert_awaited_once()


async def test_client_version_probe_preserves_context_and_reuses_the_binary_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = tmp_path / "ssh.exe"
    executable.touch()
    capture = AsyncMock(return_value=subprocess.CompletedProcess(
        [], 0, "", "OpenSSH_for_Windows_fixture",
    ))
    monkeypatch.setattr(profile_probe, "capture", capture)
    monkeypatch.setattr(proxy, "_CLIENT_SHELLS", {})
    environment = {"FIXTURE_CONTEXT": "selected"}
    for _ in range(2):
        assert await proxy._resolve_shell(
            str(executable), cwd=str(tmp_path), environment=environment,
        ) is None
    capture.assert_awaited_once_with(
        [str(executable), "-V"], timeout=5, cwd=str(tmp_path), environment=environment,
    )


async def test_concurrent_client_resolutions_share_the_original_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = tmp_path / "ssh.exe"
    executable.touch()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def capture(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return subprocess.CompletedProcess([], 0, "OpenSSH_for_Windows_fixture", "")

    monkeypatch.setattr(profile_probe, "capture", capture)
    monkeypatch.setattr(proxy, "_CLIENT_SHELLS", {})
    tasks = [asyncio.create_task(proxy._resolve_shell(str(executable))) for _ in range(16)]
    try:
        await entered.wait()
        await asyncio.sleep(0)
        assert calls == 1
    finally:
        release.set()
        results = await asyncio.gather(*tasks)
    assert results == [None] * 16


async def test_distinct_clients_probe_concurrently_without_growing_the_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    release, entered = asyncio.Event(), asyncio.Event()
    calls = 0
    executables = [tmp_path / f"ssh-{index}.exe" for index in range(12)]
    for executable in executables:
        executable.touch()

    async def capture(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == len(executables):
            entered.set()
        await release.wait()
        return subprocess.CompletedProcess([], 0, "OpenSSH_for_Windows_fixture", "")

    monkeypatch.setattr(profile_probe, "capture", capture)
    monkeypatch.setattr(proxy, "_CLIENT_SHELLS", {})
    tasks = [asyncio.create_task(proxy._resolve_shell(str(path))) for path in executables]
    try:
        await asyncio.wait_for(entered.wait(), 2)
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert len(proxy._CLIENT_SHELLS) == 8


@pytest.mark.parametrize("cancel_owner", [False, True])
async def test_client_probe_cancellation_preserves_other_waiters_and_allows_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_owner: bool,
) -> None:
    executable = tmp_path / "ssh.exe"
    executable.touch()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def capture(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return subprocess.CompletedProcess([], 0, "OpenSSH_for_Windows_fixture", "")

    monkeypatch.setattr(profile_probe, "capture", capture)
    monkeypatch.setattr(proxy, "_CLIENT_SHELLS", {})
    owner = asyncio.create_task(proxy._resolve_shell(str(executable)))
    await entered.wait()
    waiter = asyncio.create_task(proxy._resolve_shell(str(executable)))
    await asyncio.sleep(0)
    cancelled, retained = (owner, waiter) if cancel_owner else (waiter, owner)
    try:
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not retained.done()
    finally:
        release.set()
        await asyncio.gather(owner, waiter, return_exceptions=True)
    assert await retained is None
    assert await proxy._resolve_shell(str(executable)) is None
    assert calls == (2 if cancel_owner else 1)


def test_client_probe_coordination_survives_sequential_event_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    executable = tmp_path / "ssh.exe"
    executable.touch()
    async def identify(*args: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(0)
        return subprocess.CompletedProcess([], 0, "OpenSSH_for_Windows_fixture", "")

    capture = AsyncMock(side_effect=identify)
    monkeypatch.setattr(profile_probe, "capture", capture)

    async def resolve() -> None:
        await asyncio.gather(*(proxy._resolve_shell(str(executable)) for _ in range(2)))

    for _ in range(2):
        monkeypatch.setattr(proxy, "_CLIENT_SHELLS", {})
        asyncio.run(resolve())
    assert capture.await_count == 2
