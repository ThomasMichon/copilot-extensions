"""Tests for ConnectionManager."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import ANY, AsyncMock, patch

import pytest

from ssh_manager.config_sources import SSHConfig, SSHProfileSource
from ssh_manager.confirmed_forwards import ForwardConfirmationError
from ssh_manager.manager import (
    CommandResult,
    ConnectionInfo,
    ConnectionManager,
    get_default_manager,
)
from ssh_manager.platform import MultiplexMode, PlatformInfo
from ssh_manager.process import terminate_ssh_process_tree


@pytest.fixture
def unix_platform(tmp_path: Path) -> PlatformInfo:
    """A Unix-like platform with ControlMaster support."""
    return PlatformInfo(
        mode=MultiplexMode.CONTROL_MASTER,
        socket_dir=tmp_path / "sockets",
        max_socket_path=108,
    )


@pytest.fixture
def win_platform(tmp_path: Path) -> PlatformInfo:
    """A Windows platform without ControlMaster."""
    return PlatformInfo(
        mode=MultiplexMode.DIRECT,
        socket_dir=tmp_path / "sockets",
        max_socket_path=260,
    )


@pytest.fixture
def source() -> SSHProfileSource:
    """A basic SSH profile source."""
    return SSHProfileSource(host_alias="test-host")


@pytest.mark.asyncio
async def test_direct_mode_cannot_claim_forward_confirmation(
    win_platform: PlatformInfo, source: SSHProfileSource,
) -> None:
    manager = ConnectionManager(win_platform)
    with pytest.raises(ForwardConfirmationError):
        await manager.ensure_connected(
            "test-host", source, ["-R 127.0.0.1:20417:127.0.0.1:20418"],
            confirm_session_remote_forwards=True,
        )
    assert not manager.list_connections()


@pytest.mark.asyncio
async def test_forward_confirmation_requires_an_explicit_listener_address(
    unix_platform: PlatformInfo, source: SSHProfileSource, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = SSHConfig("test-host", effective_config=(("clearallforwardings", "no"),))
    monkeypatch.setattr(source, "get_ssh_config", lambda: config)
    manager = ConnectionManager(unix_platform)
    start = AsyncMock()
    monkeypatch.setattr(manager, "_connect_with_retry", start)
    with pytest.raises(ForwardConfirmationError):
        await manager.ensure_connected(
            "test-host", source, ["-R 20417:127.0.0.1:20418"],
            confirm_session_remote_forwards=True,
        )
    start.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Foreground ControlMaster is POSIX-only")
async def test_foreground_master_output_cannot_block_its_process(
    unix_platform: PlatformInfo, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = ConnectionManager(unix_platform)
    monkeypatch.setattr(manager, "_wait_for_socket", AsyncMock())

    async def verbose_client(
        *_args: str, stdin: int, stdout: int, stderr: int, **_kwargs: object,
    ) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            sys.executable, "-c",
            "import sys; sys.stdout.buffer.write(b'o' * 1048576); "
            "sys.stderr.buffer.write(b'e' * 1048576)",
            stdin=stdin, stdout=stdout, stderr=stderr, start_new_session=True,
        )

    monkeypatch.setattr("ssh_manager.manager.create_ssh_subprocess", verbose_client)
    process = await manager._start_control_master(
        SSHConfig("test-host"), unix_platform.socket_dir / "socket", [], foreground=True,
    )
    try:
        assert await asyncio.wait_for(process.wait(), timeout=5) == 0
    finally:
        if process.returncode is None:
            await terminate_ssh_process_tree(process)


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", [0, 1], ids=["confirmed", "unconfirmed"])
async def test_session_forwards_are_confirmed_before_the_master_is_published(
    unix_platform: PlatformInfo, monkeypatch: pytest.MonkeyPatch, ack: int,
) -> None:
    manager = ConnectionManager(unix_platform)
    master = SimpleNamespace(returncode=None)
    config = SSHConfig("test-host", effective_config=(("localforward", "1234 127.0.0.1:1235"),))
    source = SSHProfileSource(host_alias="test-host")
    monkeypatch.setattr(source, "get_ssh_config", lambda: config)
    start = AsyncMock(return_value=master)
    terminate = AsyncMock()
    monkeypatch.setattr(manager, "_connect_with_retry", start)
    monkeypatch.setattr("ssh_manager.manager._terminate_process_tree", terminate)
    forward = "-R 127.0.0.1:20417:127.0.0.1:20418"
    ready = asyncio.Event()
    ack_received = asyncio.Event()

    async def wait() -> int:
        ready.set()
        await ack_received.wait()
        return ack

    client = AsyncMock(return_value=SimpleNamespace(returncode=ack, wait=wait))
    monkeypatch.setattr("ssh_manager.confirmed_forwards.create_ssh_subprocess", client)
    connect = asyncio.create_task(manager.ensure_connected(
        "test-host", source, [forward], confirm_session_remote_forwards=True,
    ))
    try:
        await asyncio.wait_for(ready.wait(), timeout=2.0)
        assert not manager.list_connections()
        start_call, client_call = start.await_args, client.await_args
        assert start_call is not None and client_call is not None
        assert start_call.args[2] == []
        assert client_call.args == (
            "ssh", "-F", "none", "-S", str(start_call.args[1]), "-O", "forward",
            "-R", "127.0.0.1:20417:127.0.0.1:20418", "--", "test-host",
        )
    finally:
        ack_received.set()
    if ack:
        with pytest.raises(ForwardConfirmationError) as refused:
            await connect
        assert refused.value.index == 0
        assert not manager.list_connections()
        terminate.assert_awaited_once_with(master, redact=ANY)
    else:
        info = await connect
        assert info.session_forwards_confirmed
        assert await manager.ensure_connected(
            "test-host", source, preserve_existing_forwards=True,
        ) is info
        start.assert_awaited_once()
        client.assert_awaited_once()
        channel = AsyncMock(return_value=SimpleNamespace(returncode=None))
        monkeypatch.setattr("ssh_manager.manager.create_ssh_subprocess", channel)
        with pytest.raises(ForwardConfirmationError):
            await manager.open_stdio_channel(
                "test-host", "echo ok",
                required_session_forwards=["-R 127.0.0.1:20419:127.0.0.1:20418"],
            )
        channel.assert_not_awaited()
        await manager.open_stdio_channel("test-host", "echo ok", required_session_forwards=[forward])
        channel_call = channel.await_args
        assert channel_call is not None
        assert channel_call.args[1:3] == ("-S", str(info.socket_path))
        assert "ProxyCommand=false" in channel_call.args


class TestCommandResult:
    """CommandResult dataclass tests."""

    def test_ok_on_zero_exit(self) -> None:
        r = CommandResult(stdout="hello", stderr="", exit_code=0)
        assert r.ok is True

    def test_not_ok_on_nonzero_exit(self) -> None:
        r = CommandResult(stdout="", stderr="error", exit_code=1)
        assert r.ok is False

    def test_not_ok_on_timeout(self) -> None:
        r = CommandResult(stdout="", stderr="", exit_code=0, timed_out=True)
        assert r.ok is False

    def test_check_raises_on_failure(self) -> None:
        r = CommandResult(stdout="", stderr="bad", exit_code=1)
        with pytest.raises(Exception):
            r.check()

    def test_check_raises_on_timeout(self) -> None:
        r = CommandResult(stdout="", stderr="", exit_code=0, timed_out=True)
        with pytest.raises(TimeoutError):
            r.check()


@pytest.mark.asyncio
async def test_process_cleanup_bounds_windows_taskkill(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock
    import ssh_manager.manager as module
    import ssh_manager.process as process_module

    child = SimpleNamespace(pid=12345, returncode=None, kill=Mock())

    async def wait() -> int:
        child.returncode = 1
        return 1

    child.wait = wait
    kill = Mock(side_effect=subprocess.TimeoutExpired("taskkill", 3))
    monkeypatch.setattr(process_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(subprocess, "run", kill)

    await module._terminate_process_tree(cast(asyncio.subprocess.Process, child))

    assert kill.call_args.kwargs["timeout"] == 3.0
    child.kill.assert_called_once()
    assert child.returncode is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("redact", [False, True], ids=["default", "redacted"])
@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_process_cleanup_finishes_reaping_before_propagating_cancellation(
    monkeypatch: pytest.MonkeyPatch, cancel_count: int, redact: bool,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock
    import ssh_manager.manager as module
    import ssh_manager.process as process_module

    entered, release = asyncio.Event(), asyncio.Event()
    child = SimpleNamespace(pid=12345, returncode=None, kill=Mock())

    async def wait() -> int:
        entered.set()
        await release.wait()
        child.returncode = 1
        return 1

    child.wait = wait
    monkeypatch.setattr(process_module, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(subprocess, "run", Mock())
    cleanup = asyncio.create_task(module._terminate_process_tree(
        cast(asyncio.subprocess.Process, child), redact=redact,
    ))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        for _ in range(cancel_count):
            cleanup.cancel()
            await asyncio.sleep(0)
            assert not cleanup.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await cleanup
    assert child.returncode is not None


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows Job ownership")
async def test_taskkill_timeout_still_reaps_the_owned_native_process_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert sys.platform == "win32"
    from unittest.mock import Mock
    from agent_procutil import spawn_in_kill_on_close_job
    from agent_procutil._daemon_instance_identity import birth_identity
    from agent_procutil.process_retirement import PinnedProcess
    import ssh_manager.manager as module
    from ssh_manager.proxy import _track_owner_job

    script = (
        "import subprocess,sys,time\n"
        "child=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],"
        "stdin=subprocess.DEVNULL,stdout=sys.stdout,stderr=sys.stderr,"
        "creationflags=subprocess.CREATE_NO_WINDOW)\n"
        "print(child.pid,flush=True)\n"
        "time.sleep(30)\n"
    )
    root, job = await spawn_in_kill_on_close_job(
        sys.executable, "-c", script,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW"),
    )
    descendant = None
    try:
        assert job is not None and root.stdout is not None
        _track_owner_job(root, job)
        pid = int(await asyncio.wait_for(root.stdout.readline(), timeout=5))
        descendant = PinnedProcess(pid, birth_identity(pid))
        monkeypatch.setattr(
            subprocess, "run",
            Mock(side_effect=subprocess.TimeoutExpired("taskkill", 3)),
        )
        started = time.monotonic()
        await module._terminate_process_tree(root)
        assert root.returncode is not None
        assert await asyncio.to_thread(descendant.exited, 2)
        assert time.monotonic() - started < module.EXEC_COMMAND_CLEANUP_TIMEOUT
    finally:
        if job is not None:
            job.close()
        if root.returncode is None:
            root.kill()
        await asyncio.wait_for(root.wait(), timeout=5)
        if descendant is not None:
            try:
                if not descendant.exited():
                    descendant.terminate()
            finally:
                descendant.close()


@pytest.mark.asyncio
async def test_command_cancellation_joins_registered_proxy_cleanup(
    monkeypatch: pytest.MonkeyPatch, win_platform: PlatformInfo, source: SSHProfileSource,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock
    from ssh_manager.process import register_process_cleanup, _CLEANUPS

    entered, release = asyncio.Event(), asyncio.Event()
    child = SimpleNamespace(
        pid=12345, returncode=None, kill=Mock(),
        communicate=AsyncMock(side_effect=asyncio.CancelledError),
    )

    async def wait() -> int:
        child.returncode = 1
        return 1

    async def close_proxy() -> None:
        entered.set()
        await release.wait()

    child.wait = wait
    register_process_cleanup(cast(asyncio.subprocess.Process, child), close_proxy)
    manager = ConnectionManager(platform=win_platform)
    await manager.ensure_connected("test-host", source)
    monkeypatch.setattr("ssh_manager.manager.create_ssh_subprocess", AsyncMock(return_value=child))
    monkeypatch.setattr("ssh_manager.manager.subprocess.run", Mock())
    task = asyncio.create_task(manager.exec_command("test-host", "true", timeout=1))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        cleaned = id(child) not in _CLEANUPS
        entry = _CLEANUPS.pop(id(child), None)
        if entry is not None and entry.task is not None:
            await entry.task
    assert cleaned


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows broker Job ownership")
async def test_cancelled_command_joins_native_broker_and_root_teardown(
    monkeypatch: pytest.MonkeyPatch, win_platform: PlatformInfo, source: SSHProfileSource,
) -> None:
    assert sys.platform == "win32"
    from unittest.mock import Mock
    from agent_procutil import JobHandle, spawn_in_kill_on_close_job
    from ssh_manager import proxy
    from ssh_manager.process import register_process_cleanup, _CLEANUPS
    import ssh_manager.manager as module

    script = "import time; print('ready',flush=True); time.sleep(30)"
    broker = proxy._ProxyBroker([sys.executable, "-c", script], None)
    children: list[asyncio.subprocess.Process] = []
    spawn = broker._spawn_child

    async def record_child() -> tuple[asyncio.subprocess.Process, JobHandle | None]:
        child, handle = await spawn()
        children.append(child)
        return child, handle

    monkeypatch.setattr(broker, "_spawn_child", record_child)
    port = await broker.start()
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    root: asyncio.subprocess.Process | None = None
    job: JobHandle | None = None
    task: asyncio.Task[object] | None = None
    try:
        writer.write(broker.capability.encode("ascii"))
        await writer.drain()
        assert (await asyncio.wait_for(reader.readline(), timeout=5)).rstrip() == b"ready"
        child_jobs = list(broker._child_jobs)
        assert len(child_jobs) == 1
        root, job = await spawn_in_kill_on_close_job(
            sys.executable, "-c", "import time; time.sleep(30)",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW"),
        )
        proxy._track_owner_job(root, job)
        register_process_cleanup(root, broker.close)
        manager = ConnectionManager(platform=win_platform)
        info = await manager.ensure_connected("test-host", source)
        monkeypatch.setattr(module, "create_ssh_subprocess", AsyncMock(return_value=root))
        monkeypatch.setattr(
            subprocess, "run",
            Mock(side_effect=subprocess.TimeoutExpired("taskkill", 3)),
        )
        task = asyncio.create_task(manager.exec_command("test-host", "true", timeout=30))
        async def registered() -> None:
            while root not in info.child_processes:
                await asyncio.sleep(0)

        await asyncio.wait_for(registered(), timeout=2)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=module.EXEC_COMMAND_CLEANUP_TIMEOUT + 1)
        assert time.monotonic() - started < module.EXEC_COMMAND_CLEANUP_TIMEOUT
        assert root.returncode is not None
        assert len(children) == 1 and children[0].returncode is not None
        assert not broker._clients and not broker._cleanups and not broker._child_jobs
        assert id(root) not in _CLEANUPS
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        writer.close()
        await writer.wait_closed()
        await broker.close()
        if job is not None:
            job.close()
        if root is not None:
            if root.returncode is None:
                root.kill()
            await asyncio.wait_for(root.wait(), timeout=5)


class TestConnectionManagerDirect:
    """ConnectionManager tests for direct (Windows) mode."""

    @pytest.mark.asyncio
    async def test_ensure_connected_direct_mode(self, win_platform: PlatformInfo, source: SSHProfileSource) -> None:
        """Direct mode creates a connection entry without a master process."""
        manager = ConnectionManager(platform=win_platform)
        info = await manager.ensure_connected("test-host", source)
        assert info.host == "test-host"
        assert info.master_process is None
        assert info.multiplexed is False

    @pytest.mark.asyncio
    async def test_ensure_connected_is_idempotent(self, win_platform: PlatformInfo, source: SSHProfileSource) -> None:
        """Second call returns same connection."""
        manager = ConnectionManager(platform=win_platform)
        info1 = await manager.ensure_connected("test-host", source)
        info2 = await manager.ensure_connected("test-host", source)
        assert info1 is info2

    @pytest.mark.asyncio
    async def test_ensure_connected_offloads_blocking_config_fetch(
        self, win_platform: PlatformInfo
    ) -> None:
        """A blocking get_ssh_config() must not stall the event loop (#166).

        A CodespaceConfigSource's get_ssh_config() runs a synchronous
        ``gh codespace ssh --config`` that cold-starts a Shutdown CodeSpace and
        can block 60-120s. If ensure_connected() called it directly on the loop
        the daemon would stop serving /health and the watchdog would force-exit
        it mid-connect. This proves the call is off-loaded: a concurrent coroutine
        keeps making progress while get_ssh_config() blocks.
        """
        inner = SSHProfileSource(host_alias="test-host")

        class _BlockingSource:
            def get_ssh_config(self) -> SSHConfig:
                time.sleep(0.3)  # synchronous stall, like a cold-boot config fetch
                return inner.get_ssh_config()

            def refresh(self) -> SSHConfig:
                return self.get_ssh_config()

        manager = ConnectionManager(platform=win_platform)
        ticks = 0

        async def _ticker() -> None:
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.01)

        ticker = asyncio.create_task(_ticker())
        try:
            info = await manager.ensure_connected("test-host", _BlockingSource())
        finally:
            ticker.cancel()

        assert info.host == "test-host"
        # On-loop the 0.3s block would let the 10ms ticker fire at most once;
        # off-loaded it keeps ticking (~25-30 times). A margin guards flake.
        assert ticks >= 5

    @pytest.mark.asyncio
    async def test_disconnect_removes_connection(self, win_platform: PlatformInfo, source: SSHProfileSource) -> None:
        """After disconnect, the host is removed from connections."""
        manager = ConnectionManager(platform=win_platform)
        await manager.ensure_connected("test-host", source)
        assert len(manager.list_connections()) == 1
        await manager.disconnect("test-host")
        assert len(manager.list_connections()) == 0

    @pytest.mark.asyncio
    async def test_disconnect_nonexistent_is_noop(self, win_platform: PlatformInfo) -> None:
        """Disconnecting a host that isn't connected should not raise."""
        manager = ConnectionManager(platform=win_platform)
        await manager.disconnect("no-such-host")

    @pytest.mark.asyncio
    async def test_guarded_exec_without_input_refuses_before_spawn(
        self, win_platform: PlatformInfo, source: SSHProfileSource, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ssh_manager import manager as manager_module

        manager = ConnectionManager(platform=win_platform)
        await manager.ensure_connected("test-host", source)
        spawn, admit = AsyncMock(), AsyncMock()
        monkeypatch.setattr(manager_module, "create_ssh_subprocess", spawn)
        try:
            with pytest.raises(ValueError, match="before_input requires input_bytes"):
                await manager.exec_command("test-host", "fixture", before_input=admit)
            spawn.assert_not_called()
            admit.assert_not_called()
        finally:
            await manager.disconnect("test-host")

    @pytest.mark.asyncio
    async def test_guarded_exec_writes_input_once_after_admission(
        self, win_platform: PlatformInfo, source: SSHProfileSource, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ssh_manager import manager as manager_module

        manager = ConnectionManager(platform=win_platform)
        await manager.ensure_connected("test-host", source)
        steps: list[str | bytes] = []
        pipe = SimpleNamespace(write=steps.append, close=lambda: steps.append("close"), is_closing=lambda: False)
        process = SimpleNamespace(stdin=pipe, returncode=None)

        async def communicate(input: bytes | None) -> tuple[bytes, bytes]:
            assert input is None
            process.returncode = 0
            steps.append("read")
            return b"fixture", b""

        async def admit() -> None:
            steps.append("admitted")

        process.communicate = communicate
        monkeypatch.setattr(manager_module, "create_ssh_subprocess", AsyncMock(return_value=process))
        result = await manager.exec_command("test-host", "fixture", input_bytes=b"data", before_input=admit)
        assert result.ok and result.stdout == "fixture"
        assert steps == ["admitted", b"data", "close", "read"]
        await manager.disconnect("test-host")

    @pytest.mark.asyncio
    async def test_guarded_output_timeout_does_not_wait_again_for_unconfirmed_child(
        self, win_platform: PlatformInfo, source: SSHProfileSource, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ssh_manager import manager as manager_module

        manager = ConnectionManager(platform=win_platform)
        owner = await manager.ensure_connected("test-host", source)
        writes: list[bytes] = []
        pipe = SimpleNamespace(write=writes.append, close=lambda: None, is_closing=lambda: False)

        async def broken_output(input: bytes | None = None) -> tuple[bytes, bytes]:
            assert input is None
            await asyncio.Event().wait()
            return b"", b""

        process = SimpleNamespace(stdin=pipe, returncode=None, communicate=AsyncMock(side_effect=broken_output))
        terminate = AsyncMock()
        monkeypatch.setattr(manager_module, "create_ssh_subprocess", AsyncMock(return_value=process))
        monkeypatch.setattr(manager_module, "_terminate_process_tree", terminate)
        try:
            result = await asyncio.wait_for(
                manager.exec_command(
                    "test-host", "fixture", timeout=.1, input_bytes=b"data", before_input=AsyncMock(return_value=None),
                ),
                2,
            )
            assert result.timed_out and result.exit_code == -1
            assert writes == [b"data"] and process in owner.child_processes
            process.communicate.assert_awaited_once()
            terminate.assert_awaited_once()
        finally:
            process.returncode = 0
            await manager.disconnect("test-host")

    @pytest.mark.asyncio
    async def test_guarded_exec_timeout_ends_child_wait_without_sending_input(
        self, win_platform: PlatformInfo, source: SSHProfileSource, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ssh_manager import manager as manager_module
        from ssh_manager.connection_info import GuardedInputUnavailable

        manager = ConnectionManager(platform=win_platform)
        owner = await manager.ensure_connected("test-host", source)
        blocked, release, termination = asyncio.Event(), asyncio.Event(), asyncio.Event()
        written: list[bytes] = []
        pipe = SimpleNamespace(write=written.append, close=lambda: None, is_closing=lambda: False)
        process = SimpleNamespace(
            stdin=pipe, returncode=None, communicate=AsyncMock(return_value=(b"fixture", b"")),
        )

        async def admit() -> None:
            blocked.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()
                raise

        async def terminate(_child: asyncio.subprocess.Process, **_kwargs: object) -> None:
            termination.set()

        monkeypatch.setattr(manager_module, "create_ssh_subprocess", AsyncMock(return_value=process))
        monkeypatch.setattr(manager_module, "_terminate_process_tree", terminate)
        running = asyncio.create_task(
            manager.exec_command("test-host", "fixture", timeout=.1, input_bytes=b"data", before_input=admit)
        )
        try:
            await asyncio.wait_for(blocked.wait(), 2)
            await asyncio.wait_for(termination.wait(), 2)
            assert process in owner.child_processes and not running.done()
            with pytest.raises(TimeoutError, match="SSH command input cleanup is pending"):
                await asyncio.wait_for(manager.disconnect("test-host", require_exit=True), 1)
            release.set()
            with pytest.raises(GuardedInputUnavailable):
                await running
            assert not written and process in owner.child_processes
            process.communicate.assert_not_awaited()
        finally:
            release.set()
            if not running.done():
                running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            process.returncode = 0
            await manager.disconnect("test-host")

    @pytest.mark.asyncio
    async def test_guarded_exec_serializes_admission_and_input_with_retirement(
        self, win_platform: PlatformInfo, source: SSHProfileSource, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ssh_manager import manager as manager_module

        manager = ConnectionManager(platform=win_platform)
        await manager.ensure_connected("test-host", source)
        entered, release = asyncio.Event(), asyncio.Event()
        observed: list[str | bytes] = []
        pipe = SimpleNamespace(write=observed.append, close=lambda: None, is_closing=lambda: False)
        process = SimpleNamespace(
            stdin=pipe, returncode=None, communicate=AsyncMock(return_value=(b"fixture", b"")),
        )

        async def admit() -> None:
            entered.set()
            await release.wait()
            observed.append("admitted")

        async def terminate(_child: asyncio.subprocess.Process, **_kwargs: object) -> None:
            observed.append("retired")
            process.returncode = 0

        monkeypatch.setattr(manager_module, "create_ssh_subprocess", AsyncMock(return_value=process))
        monkeypatch.setattr(manager_module, "_terminate_process_tree", terminate)
        running = asyncio.create_task(
            manager.exec_command("test-host", "fixture", input_bytes=b"data", before_input=admit)
        )
        await asyncio.wait_for(entered.wait(), 2)
        retirement = asyncio.create_task(manager.disconnect("test-host", require_exit=True))
        try:
            finished, _ = await asyncio.wait({retirement}, timeout=.05)
            assert not finished and not observed
            release.set()
            await asyncio.gather(running, retirement)
            assert observed == ["admitted", b"data", "retired"]
        finally:
            release.set()
            await asyncio.gather(running, retirement, return_exceptions=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stdio", [False, True])
    async def test_confirmed_disconnect_waits_for_admitted_spawn(
        self, win_platform: PlatformInfo, source: SSHProfileSource, monkeypatch: pytest.MonkeyPatch, stdio: bool,
    ) -> None:
        from ssh_manager import manager as manager_module

        manager = ConnectionManager(platform=win_platform)
        info = await manager.ensure_connected("test-host", source)
        entering, release = asyncio.Event(), asyncio.Event()
        process = SimpleNamespace(returncode=None, communicate=AsyncMock())
        child = cast(asyncio.subprocess.Process, process)
        terminate_attempts: list[asyncio.subprocess.Process] = []

        async def spawn(*_args: object, **_kwargs: object) -> asyncio.subprocess.Process:
            entering.set()
            await release.wait()
            return child

        async def terminate(proc: asyncio.subprocess.Process, **_kwargs: object) -> None:
            terminate_attempts.append(proc)

        monkeypatch.setattr(manager_module, "create_ssh_subprocess", spawn)
        monkeypatch.setattr(manager_module, "_terminate_process_tree", terminate)
        pending = asyncio.create_task(
            manager.open_stdio_channel("test-host", "fixture") if stdio
            else manager.exec_command("test-host", "fixture", input_bytes=b"fixture")
        )
        try:
            await asyncio.wait_for(entering.wait(), 2)
            with pytest.raises(TimeoutError):
                await manager.disconnect("test-host", require_exit=True)
            assert not manager.list_connections() and not info.child_processes
            release.set()
            with pytest.raises(RuntimeError, match="retired"):
                await pending
            assert info.child_processes == [child]
            process.communicate.assert_not_awaited()
            with pytest.raises(TimeoutError):
                await manager.disconnect("test-host", require_exit=True)
            assert child in info.child_processes and terminate_attempts == [child, child]
            process.returncode = 0
            await manager.disconnect("test-host", require_exit=True)
            assert not info.child_processes
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
            process.returncode = 0
            await manager.disconnect("test-host", require_exit=True)

    @pytest.mark.asyncio
    async def test_direct_retirement_waits_for_exited_childs_registered_cleanup(
        self, win_platform: PlatformInfo, source: SSHProfileSource, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ssh_manager import connection_info, manager as manager_module
        from ssh_manager.process import register_process_cleanup, run_process_cleanup

        manager = ConnectionManager(platform=win_platform)
        info = await manager.ensure_connected("test-host", source)
        closing, release = asyncio.Event(), asyncio.Event()
        process = SimpleNamespace(returncode=0, communicate=AsyncMock(return_value=(b"fixture", b"")))
        child = cast(asyncio.subprocess.Process, process)

        async def close_proxy() -> None:
            closing.set()
            await release.wait()

        register_process_cleanup(child, close_proxy)
        monkeypatch.setattr(manager_module, "create_ssh_subprocess", AsyncMock(return_value=process))
        monkeypatch.setattr(connection_info, "_CONFIRM_CLEANUP_TIMEOUT", .05, raising=False)
        try:
            assert (await manager.exec_command("test-host", "fixture")).ok
            assert info.child_processes == [child]
            with pytest.raises(TimeoutError, match="SSH child cleanup is pending"):
                await manager.disconnect("test-host", require_exit=True)
            assert closing.is_set() and info.child_processes == [child]
            release.set()
            await manager.disconnect("test-host", require_exit=True)
            assert not info.child_processes
        finally:
            release.set()
            await run_process_cleanup(child)
            await manager.disconnect("test-host", require_exit=True)

    @pytest.mark.asyncio
    async def test_confirmed_disconnect_retries_cancelled_stdio_cleanup(
        self, win_platform: PlatformInfo, source: SSHProfileSource, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from ssh_manager import manager as manager_module

        manager = ConnectionManager(platform=win_platform)
        info = await manager.ensure_connected("test-host", source)
        process = SimpleNamespace(stdin=None, returncode=None, wait=AsyncMock(side_effect=TimeoutError))
        child = cast(asyncio.subprocess.Process, process)
        info.child_processes.append(child)
        monkeypatch.setattr(manager_module, "terminate_ssh_process_tree", AsyncMock())
        await manager.close_stdio_channel("test-host", child)
        assert info.child_processes == [child]

        async def exited(proc: asyncio.subprocess.Process, **_kwargs: object) -> None:
            assert proc is child
            process.returncode = 0

        terminate = AsyncMock(side_effect=asyncio.CancelledError)
        monkeypatch.setattr(manager_module, "_terminate_process_tree", terminate)
        with pytest.raises(asyncio.CancelledError):
            await manager.disconnect("test-host", require_exit=True)
        with pytest.raises(RuntimeError, match="disconnect is pending"):
            await manager.ensure_connected("test-host", source)
        assert info.child_processes == [child] and not manager.list_connections()
        monkeypatch.setattr(manager_module, "_terminate_process_tree", exited)
        await manager.disconnect("test-host", require_exit=True)
        assert not info.child_processes
        assert await manager.ensure_connected("test-host", source) is not info
        await manager.disconnect("test-host")

    @pytest.mark.asyncio
    async def test_list_connections(self, win_platform: PlatformInfo) -> None:
        """list_connections returns all active connections."""
        manager = ConnectionManager(platform=win_platform)
        s1 = SSHProfileSource(host_alias="host-a")
        s2 = SSHProfileSource(host_alias="host-b")
        await manager.ensure_connected("host-a", s1)
        await manager.ensure_connected("host-b", s2)
        conns = manager.list_connections()
        assert len(conns) == 2
        hosts = {c.host for c in conns}
        assert hosts == {"host-a", "host-b"}

    @pytest.mark.asyncio
    async def test_disconnect_all(self, win_platform: PlatformInfo) -> None:
        """disconnect_all removes everything."""
        manager = ConnectionManager(platform=win_platform)
        s1 = SSHProfileSource(host_alias="host-a")
        s2 = SSHProfileSource(host_alias="host-b")
        await manager.ensure_connected("host-a", s1)
        await manager.ensure_connected("host-b", s2)
        await manager.disconnect_all()
        assert len(manager.list_connections()) == 0


class TestConnectionManagerIdentity:
    """Tests for connection identity matching."""

    @pytest.mark.asyncio
    async def test_reconnects_on_identity_change(self, win_platform: PlatformInfo) -> None:
        """Changing user triggers reconnect."""
        manager = ConnectionManager(platform=win_platform)
        s1 = SSHProfileSource(host_alias="server", user="alice")
        s2 = SSHProfileSource(host_alias="server", user="bob")

        info1 = await manager.ensure_connected("server", s1)
        info2 = await manager.ensure_connected("server", s2)
        # Should be a different connection
        assert info1.connection_identity != info2.connection_identity

    @pytest.mark.asyncio
    async def test_reconnects_on_port_forward_change(self, win_platform: PlatformInfo, source: SSHProfileSource) -> None:
        """Changing port forwards triggers reconnect."""
        manager = ConnectionManager(platform=win_platform)
        await manager.ensure_connected("test-host", source, ["-R 9847:localhost:9847"])
        info2 = await manager.ensure_connected("test-host", source, ["-R 9999:localhost:9999"])
        assert info2.port_forwards == ["-R 9999:localhost:9999"]

    @pytest.mark.asyncio
    async def test_preserves_existing_forwards_for_shared_carrier(
        self, win_platform: PlatformInfo, source: SSHProfileSource
    ) -> None:
        manager = ConnectionManager(platform=win_platform)
        info1 = await manager.ensure_connected(
            "test-host", source, ["-R 9847:localhost:9847"]
        )

        info2 = await manager.ensure_connected(
            "test-host",
            source,
            preserve_existing_forwards=True,
        )

        assert info2 is info1
        assert info2.port_forwards == ["-R 9847:localhost:9847"]

    @pytest.mark.asyncio
    async def test_separate_carrier_namespace_survives_forwarded_connection(
        self, unix_platform: PlatformInfo, source: SSHProfileSource
    ) -> None:
        manager = ConnectionManager(platform=unix_platform)
        master = AsyncMock()
        master.returncode = None
        with patch.object(
            manager,
            "_start_control_master",
            new=AsyncMock(return_value=master),
        ):
            carrier = await manager.ensure_connected(
                "carrier:test-host", source
            )
            forwarded = await manager.ensure_connected(
                "test-host", source, ["-R 9847:localhost:9847"]
            )

        connections = {
            connection.host: connection for connection in manager.list_connections()
        }
        assert connections["carrier:test-host"] is carrier
        assert connections["test-host"] is forwarded
        assert carrier.port_forwards == []
        assert forwarded.port_forwards == ["-R 9847:localhost:9847"]
        assert carrier.socket_path != forwarded.socket_path

    @pytest.mark.asyncio
    async def test_direct_mode_splits_port_forward_into_tokens(
        self, win_platform: PlatformInfo, source: SSHProfileSource
    ) -> None:
        """Direct-mode forwards must be split into separate argv tokens.

        ``-R 9857:127.0.0.1:9857`` has to reach ssh as two args (``-R`` and the
        spec), not a single ``"-R 9857:127.0.0.1:9857"`` token -- otherwise the
        reverse forward (e.g. the credential relay) is malformed and silently
        does not bind. Regression guard for the agent-codespaces relay forward.
        """
        manager = ConnectionManager(platform=win_platform)
        info = await manager.ensure_connected(
            "test-host", source, ["-R 9857:127.0.0.1:9857"]
        )
        args = manager._mux_ssh_args(info)
        assert "-R" in args
        assert "9857:127.0.0.1:9857" in args
        # The unsplit single-token form must NOT be present.
        assert "-R 9857:127.0.0.1:9857" not in args
        # -R is immediately followed by its spec.
        assert args[args.index("-R") + 1] == "9857:127.0.0.1:9857"


class TestConnectionManagerExec:
    """Tests for exec_command and open_stdio_channel."""

    @pytest.mark.asyncio
    async def test_exec_command_requires_connection(self, win_platform: PlatformInfo) -> None:
        """exec_command raises if host is not connected."""
        manager = ConnectionManager(platform=win_platform)
        with pytest.raises(RuntimeError, match="No connection"):
            await manager.exec_command("no-host", "echo hello")

    @pytest.mark.asyncio
    async def test_open_stdio_requires_connection(self, win_platform: PlatformInfo) -> None:
        """open_stdio_channel raises if host is not connected."""
        manager = ConnectionManager(platform=win_platform)
        with pytest.raises(RuntimeError, match="No connection"):
            await manager.open_stdio_channel("no-host", "bash")

    @pytest.mark.asyncio
    async def test_open_stdio_uses_large_frame_limit(self, win_platform: PlatformInfo, source: SSHProfileSource) -> None:
        """open_stdio_channel must raise the StreamReader frame limit.

        ACP session/update frames carrying a large tool result can exceed
        asyncio's 64 KiB default per-line limit, overflowing readline() and
        tearing down the channel ("Connection closed"). The channel must use
        the large limit so remote ACP sessions behave like local ones.
        """
        from ssh_manager.manager import _STDIO_CHANNEL_LIMIT_BYTES

        manager = ConnectionManager(platform=win_platform)
        await manager.ensure_connected("test-host", source)

        mock_proc = AsyncMock()
        with patch("ssh_manager.proxy.spawn_in_kill_on_close_job",
                    return_value=(mock_proc, None)) as mock_exec:
            result = await manager.open_stdio_channel("test-host", "copilot --acp --stdio")

        assert result is mock_proc
        assert mock_exec.call_args[1]["limit"] == _STDIO_CHANNEL_LIMIT_BYTES
        assert _STDIO_CHANNEL_LIMIT_BYTES > 65536

    @pytest.mark.asyncio
    async def test_exec_command_builds_correct_args(self, win_platform: PlatformInfo, source: SSHProfileSource) -> None:
        """Verify SSH args are constructed correctly for exec_command."""
        manager = ConnectionManager(platform=win_platform)
        await manager.ensure_connected("test-host", source)

        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(b"output\n", b""))
        mock_proc.returncode = 0

        with patch("ssh_manager.proxy.spawn_in_kill_on_close_job",
                    return_value=(mock_proc, None)) as mock_exec:
            result = await manager.exec_command("test-host", "uname -a")

        assert result.ok
        assert result.stdout == "output"
        assert result.exit_code == 0

        # Verify SSH was called with expected args
        call_args = mock_exec.call_args[0]
        assert call_args[0] == "ssh"
        assert "test-host" in call_args
        assert "uname -a" in call_args
        assert "BatchMode=yes" in call_args

    @pytest.mark.asyncio
    async def test_disconnect_terminates_active_child_tree(self, win_platform: PlatformInfo, source: SSHProfileSource) -> None:
        """Disconnect must reap in-flight direct SSH children."""
        manager = ConnectionManager(platform=win_platform)
        info = await manager.ensure_connected("test-host", source)
        child = AsyncMock()
        child.returncode = None
        child.pid = 12345
        info.child_processes.append(child)

        with patch(
            "ssh_manager.manager._terminate_process_tree",
            new=AsyncMock(),
        ) as terminate:
            await manager.disconnect("test-host")

        terminate.assert_awaited_once_with(child, redact=ANY)
        assert child not in info.child_processes

    @pytest.mark.asyncio
    async def test_disconnect_reaps_timed_out_graceful_exit(
        self, unix_platform: PlatformInfo, tmp_path: Path
    ) -> None:
        manager = ConnectionManager(platform=unix_platform)
        socket_path = tmp_path / "master.sock"
        socket_path.touch()
        master = AsyncMock()
        master.returncode = 0
        info = ConnectionInfo(
            host="test-host",
            config=SSHConfig(host_alias="test-host"),
            socket_path=socket_path,
            master_process=master,
            platform=unix_platform,
        )
        manager._connections["test-host"] = info
        graceful = AsyncMock()
        graceful.returncode = None
        graceful.wait = AsyncMock(side_effect=asyncio.TimeoutError)

        with (
            patch(
                "ssh_manager.proxy.spawn_in_kill_on_close_job",
                return_value=(graceful, None),
            ),
            patch(
                "ssh_manager.manager._terminate_process_tree",
                new=AsyncMock(),
            ) as terminate,
        ):
            await manager.disconnect("test-host")

        terminate.assert_awaited_once_with(graceful, redact=ANY)


class TestGetDefaultManager:
    """Tests for the convenience singleton."""

    def test_returns_same_instance(self) -> None:
        # Reset for test isolation
        import ssh_manager.manager as mod
        mod._default_manager = None

        m1 = get_default_manager()
        m2 = get_default_manager()
        assert m1 is m2

        # Cleanup
        mod._default_manager = None
