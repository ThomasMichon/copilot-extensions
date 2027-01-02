"""The actual local forward owner exercised with isolated sockets, without SSH."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
import socket
import stat
import sys
import tempfile
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest

from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport
from agent_bridge.core_v2.reconciler import ReconcileOutcome, RegistrationReconciler, SessionHostTarget
from agent_bridge.core_v2.transports import (
    HostRegistration, TransportUnavailableError, VenueCapabilities, VenueTransport, tunnel_dial,
)
from agent_bridge.session_host import far_side_client, far_side_v2
from ssh_manager import PrivateUnixForward, SSHConfig, UnixEndpoint, private_forward
from ssh_manager import local_endpoint
from ssh_manager.redaction import RedactedSSHConnectionError

pytestmark = [
    pytest.mark.skipif(os.name != "posix", reason="private POSIX forward"),
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("network"),
]

Handler = Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]
_ALIAS = "fixture-ssh-alias"


async def _close(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    writer.close()
    await writer.wait_closed()


class _FakeProcess:
    def __init__(self, path: Path, raw: socket.socket, server: asyncio.AbstractServer | None) -> None:
        self.path, self.raw, self.server = path, raw, server
        self.returncode: int | None = None
        self.helper_alive = False

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        self.raw.close()
        self.returncode = 0


class _Runner:
    def __init__(self) -> None:
        self.processes: list[_FakeProcess] = []
        self.listen = True
        self.started = asyncio.Event()
        self.release: asyncio.Event | None = None
        self.handler: Handler = _close
        self.calls: list[tuple[str, ...]] = []
        self.termination_unconfirmed = False

    async def spawn(self, *argv: str, **kwargs: Any) -> _FakeProcess:
        self.calls.append(argv)
        assert kwargs["redact_diagnostics"] is True and argv[-1] == _ALIAS
        local, host, _port = argv[argv.index("-L") + 1].rsplit(":", 2)
        assert host == "127.0.0.1"
        path = Path(local)
        assert not path.exists() and len(os.fsencode(path)) <= 103
        assert stat.S_IMODE(path.parent.lstat().st_mode) == 0o700
        unix_family = getattr(socket, "AF_UNIX", None)
        assert isinstance(unix_family, int)
        raw = socket.socket(unix_family, socket.SOCK_STREAM)
        try:
            raw.bind(str(path))
            path.chmod(0o600)
            server = None
            if self.listen:
                raw.listen()
                options: dict[str, Any] = {"cleanup_socket": False} if sys.version_info >= (3, 13) else {}
                start_unix_server = getattr(asyncio, "start_unix_server", None)
                assert callable(start_unix_server)
                server = cast(asyncio.AbstractServer, await start_unix_server(self.handler, sock=raw, **options))
        except BaseException:
            raw.close()
            raise
        proc = _FakeProcess(path, raw, server)
        self.processes.append(proc)
        self.started.set()
        if self.release is not None:
            await self.release.wait()
        return proc

    async def terminate(self, process: _FakeProcess) -> None:
        if not self.termination_unconfirmed:
            await process.stop()


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> _Runner:
    result = _Runner()
    monkeypatch.setattr(private_forward, "create_ssh_subprocess", result.spawn)
    monkeypatch.setattr(private_forward, "terminate_ssh_process_tree", result.terminate)
    monkeypatch.setattr(
        private_forward, "_process_scope_settled",
        lambda process: process.returncode is not None and not process.helper_alive,
    )
    return result


def _owner() -> PrivateUnixForward:
    return PrivateUnixForward(
        SSHConfig(_ALIAS, extra_options={
            "StreamLocalBindUnlink": "yes", "StreamLocalBindMask": "0000",
            "ForkAfterAuthentication": "yes", "IgnoreUnknown": "*",
        }),
        43126, ready_timeout=.20, probe_interval=.01,
    )


@pytest.mark.parametrize(("ancestor_state", "settled"), [
    ("trusted", True), ("symlink", False), ("untrusted", False),
])
def test_missing_private_socket_root_requires_trusted_ancestor(
    monkeypatch: pytest.MonkeyPatch, ancestor_state: str, settled: bool,
) -> None:
    with tempfile.TemporaryDirectory(prefix="bridge-lease-root-", dir="/tmp") as scratch:
        parent = Path(scratch).resolve(strict=True) / "parent"
        ephemeral = parent / "ephemeral"
        parent.mkdir(mode=0o700)
        ephemeral.mkdir(mode=0o700)
        monkeypatch.setattr(local_endpoint, "_trusted_temporary_root", lambda: ephemeral)
        lease = local_endpoint._SocketLease.allocate()
        witness = lease.directory_witness()
        lease.dispose(settled_process=True)
        ephemeral.rmdir()
        if ancestor_state == "symlink":
            ephemeral.symlink_to(parent / "absent-target", target_is_directory=True)
        elif ancestor_state == "untrusted":
            parent.chmod(0o777)
        assert local_endpoint.settle_private_socket_directory(witness) is settled
        assert ephemeral.is_symlink() is (ancestor_state == "symlink")


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_gated_forward_that_cannot_start_in_time_never_runs(
    monkeypatch: pytest.MonkeyPatch, cancel: bool,
) -> None:
    import threading
    from concurrent.futures import Future, ThreadPoolExecutor

    release = threading.Event()
    submitted = asyncio.Event()
    workers: list[Future[Any]] = []
    start = Mock(side_effect=AssertionError("queued forward must not start"))
    pipe = SimpleNamespace(start=start, close=Mock())
    monkeypatch.setattr(private_forward, "CommandPipe", lambda: pipe)
    monkeypatch.setattr(private_forward, "_GATED_START_TIMEOUT_S", .05, raising=False)
    owner = PrivateUnixForward(SSHConfig(_ALIAS), 43126, caller_owned=True)
    async with contextlib.AsyncExitStack() as tasks:
        executor = tasks.enter_context(ThreadPoolExecutor(max_workers=1))
        executor.submit(release.wait)
        tasks.callback(release.set)
        submit = executor.submit

        def capture(*args: Any, **kwargs: Any) -> Future[Any]:
            future = submit(*args, **kwargs)
            workers.append(future)
            submitted.set()
            return future

        monkeypatch.setattr(executor, "submit", capture)
        monkeypatch.setattr(private_forward, "_GATED_STARTS", executor)
        witness = AsyncMock()
        task = asyncio.create_task(owner.establish(before_exec=witness))
        try:
            await asyncio.wait_for(submitted.wait(), 1)
            if cancel:
                task.cancel()
            done, _ = await asyncio.wait({task}, timeout=.5)
            assert task in done and workers[0].cancelled()
            with pytest.raises(asyncio.CancelledError if cancel else RedactedSSHConnectionError):
                await task
            start.assert_not_called()
            witness.assert_not_awaited()
            assert not owner.cleanup_pending
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_running_gated_start_settles_before_releasing_custody(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    entered = asyncio.Event()
    release = threading.Event()
    events: list[str] = []
    loop = asyncio.get_running_loop()

    def started(*_args: Any, **_kwargs: Any) -> None:
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2)
        events.append("start settled")

    def closed(_deadline: float) -> None:
        events.append("closed")

    pipe = SimpleNamespace(start=started, close=closed)
    monkeypatch.setattr(private_forward, "CommandPipe", lambda: pipe)
    owner = PrivateUnixForward(SSHConfig(_ALIAS), 43126, caller_owned=True)
    task = asyncio.create_task(owner.establish(before_exec=AsyncMock()))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and owner.cleanup_pending and not events
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not owner.cleanup_pending and events == ["start settled", "closed"]
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [None, {}])
async def test_caller_owned_forward_distinguishes_empty_environment_from_inheritance(
    monkeypatch: pytest.MonkeyPatch, pinned: dict[str, str] | None,
) -> None:
    start = Mock()
    pipe = SimpleNamespace(start=start, close=Mock())
    monkeypatch.setattr(private_forward, "CommandPipe", lambda: pipe)
    monkeypatch.setattr(private_forward, "ssh_process_env", lambda _config: pinned)
    monkeypatch.setenv("FIXTURE_PARENT_ONLY", "present")
    forward = PrivateUnixForward(SSHConfig(_ALIAS), 43126, caller_owned=True)
    monkeypatch.setattr(forward, "_wait_ready", AsyncMock())
    endpoint = await forward.establish()
    try:
        start.assert_called_once()
        env = start.call_args.args[2]
        if pinned is None:
            assert env["FIXTURE_PARENT_ONLY"] == "present"
        else:
            assert env == {}
    finally:
        await forward.cancel(endpoint)


@pytest.mark.asyncio
async def test_refresh_has_a_new_path_and_stale_cancel_cannot_touch_it(runner: _Runner) -> None:
    owner = _owner()
    first = await owner.establish()
    try:
        old = runner.processes[-1]
        assert runner.calls[-1][runner.calls[-1].index("-L") + 1] == f"{old.path}:127.0.0.1:43126"
        assert "StreamLocalBindMask=0177" in runner.calls[-1]
        assert "StreamLocalBindUnlink=no" in runner.calls[-1]
        assert "StreamLocalBindUnlink=yes" not in runner.calls[-1]
        assert "StreamLocalBindMask=0000" not in runner.calls[-1]
        assert "ForkAfterAuthentication=no" in runner.calls[-1]
        assert "ForkAfterAuthentication=yes" not in runner.calls[-1]
        assert "IgnoreUnknown=*" not in runner.calls[-1]
        second = await owner.refresh(first)
        new = runner.processes[-1]
        assert old.returncode == 0 and not old.path.parent.exists()
        assert old.path != new.path and str(new.path) not in repr(second)
        await owner.cancel(first)
        assert new.path.is_socket() and new.returncode is None
        with pytest.raises(RedactedSSHConnectionError, match="private forward connect"):
            await first.connect(asyncio.get_running_loop(), asyncio.Protocol)
        transport, _ = await second.connect(asyncio.get_running_loop(), asyncio.Protocol)
        transport.close()
    finally:
        await owner.cancel()
    assert not new.path.parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_option", [False, True])
async def test_foreground_policy_is_recognized_or_narrowly_ignored_by_selected_ssh(
    runner: _Runner, monkeypatch: pytest.MonkeyPatch, supports_option: bool,
) -> None:
    async def selected_ssh(*argv: str, **kwargs: Any) -> _FakeProcess:
        ignored: set[str] = set()
        fork_mode = None
        for index, flag in enumerate(argv[:-1]):
            if flag != "-o":
                continue
            name, _, value = argv[index + 1].partition("=")
            if name == "IgnoreUnknown":
                ignored.update(value.split(","))
            if name == "ForkAfterAuthentication":
                if supports_option:
                    fork_mode = value
                elif name not in ignored:
                    raise OSError("fixture client rejects unknown option")
        assert fork_mode == ("no" if supports_option else None)
        assert ignored == {"ForkAfterAuthentication"}
        return await runner.spawn(*argv, **kwargs)

    monkeypatch.setattr(private_forward, "create_ssh_subprocess", selected_ssh)
    owner = _owner()
    endpoint = await owner.establish()
    await owner.cancel(endpoint)


@pytest.mark.asyncio
async def test_exited_leader_with_unsettled_process_scope_does_not_dispose_or_refresh(
    runner: _Runner,
) -> None:
    owner = _owner()
    endpoint = await owner.establish()
    proc = runner.processes[-1]
    proc.helper_alive = True
    await proc.stop()
    try:
        with pytest.raises(RedactedSSHConnectionError):
            await owner.refresh(endpoint)
        assert proc.path.is_socket() and len(runner.calls) == 1 and owner.cleanup_pending
        with pytest.raises(RedactedSSHConnectionError):
            await owner.cancel(endpoint)
        assert proc.path.is_socket() and owner.cleanup_pending
    finally:
        proc.helper_alive = False
        await owner.cancel(endpoint)
    assert not proc.path.parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [False, True])
async def test_cancelled_spawn_settles_exact_forward_and_its_path(runner: _Runner, refresh: bool) -> None:
    owner = _owner()
    if refresh:
        first = await owner.establish()
        runner.started.clear()
        attempt = owner.refresh(first)
    else:
        attempt = owner.establish()
    runner.release = asyncio.Event()
    operation = asyncio.create_task(attempt)
    try:
        await asyncio.wait_for(runner.started.wait(), 2)
        operation.cancel()
        await asyncio.sleep(0)
        assert not operation.done()
        # The fake exec has bound a socket, but its process handle has not
        # made it back across the cancellation boundary yet.
        runner.release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(operation, 2)
        assert all(process.returncode == 0 for process in runner.processes)
        assert all(not process.path.parent.exists() for process in runner.processes)
        assert not owner.cleanup_pending
    finally:
        runner.release.set()
        await asyncio.gather(operation, return_exceptions=True)
        await owner.cancel()


@pytest.mark.asyncio
async def test_failed_probe_retains_unconfirmed_settlement_and_never_uses_tcp(
    runner: _Runner, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    runner.listen = False
    runner.termination_unconfirmed = True
    owner = _owner()
    try:
        with pytest.raises(RedactedSSHConnectionError) as error:
            await owner.establish()
        proc = runner.processes[-1]
        assert len(runner.calls) == 1 and proc.path.is_socket()
        assert owner.cleanup_pending and proc.returncode is None
        assert str(proc.path) not in caplog.text + str(error.value)
        assert _ALIAS not in caplog.text + str(error.value) and error.value.__cause__ is None
        with pytest.raises(RedactedSSHConnectionError):
            await owner.establish()
        assert len(runner.calls) == 1
    finally:
        runner.termination_unconfirmed = False
        await owner.cancel()
    assert proc.returncode == 0 and not proc.path.parent.exists()


@pytest.mark.asyncio
async def test_remote_adapter_keeps_failed_forward_owner_until_cleanup(
    runner: _Runner, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ssh_manager

    class ShortPrivateForward(PrivateUnixForward):
        def __init__(self, config: SSHConfig, port: int, *, caller_owned: bool = False) -> None:
            super().__init__(config, port, ready_timeout=.10, probe_interval=.01, caller_owned=caller_owned)

    monkeypatch.setattr(ssh_manager, "PrivateUnixForward", ShortPrivateForward)
    runner.listen = False
    runner.termination_unconfirmed = True
    adapter = DriverRemoteVenueTransport(
        SimpleNamespace(boundary="ssh", ssh_config=lambda: SSHConfig(_ALIAS)),
        venue_id="fixture", child_argv=["fixture"],
    )
    reg = HostRegistration("fixture", "fixture-launch", 43126, 123)
    try:
        with pytest.raises(TransportUnavailableError, match="tunnel establish failed") as failure:
            await adapter.open_tunnel(reg)
        assert "43126" not in str(failure.value) and failure.value.__cause__ is None
        with pytest.raises(TransportUnavailableError, match="pending-tunnel-cleanup"):
            await adapter.open_tunnel(reg)
        assert len(runner.processes) == 1 and runner.processes[0].path.is_socket()
    finally:
        runner.termination_unconfirmed = False
        await adapter.close_pending_tunnels()
    assert not runner.processes[0].path.parent.exists()


@pytest.mark.asyncio
async def test_reconciler_uses_supplied_attach_callback_for_unix_forward(runner: _Runner) -> None:
    owner = _owner()
    endpoint = await owner.establish()
    closer = AsyncMock()
    tunnel = SimpleNamespace(unix_endpoint=endpoint, close=closer)
    reg = HostRegistration("fixture", "fixture-launch", 43126, 123)
    target = SessionHostTarget(reg.session_id, "a" * 64, launch_id=reg.launch_id)
    venue = cast(VenueTransport, SimpleNamespace(
        capabilities=VenueCapabilities(),
        is_target_awake=AsyncMock(return_value=True),
        list_registrations=AsyncMock(return_value=[reg]),
        open_tunnel=AsyncMock(return_value=tunnel),
    ))
    custom = AsyncMock(return_value=object())
    try:
        result = await RegistrationReconciler(attach_fn=custom).reconcile_once(target, venue)
        assert result.outcome == ReconcileOutcome.RECONNECTED and result.connected is not None
        custom.assert_awaited_once_with(endpoint, None, reg, target)
        await result.connected.close()
        closer.assert_awaited_once()
    finally:
        await owner.cancel(endpoint)


@pytest.mark.asyncio
@pytest.mark.parametrize("early_exit", [False, True])
async def test_preprobe_socket_is_disposed_only_after_scope_settlement(
    runner: _Runner, monkeypatch: pytest.MonkeyPatch, early_exit: bool,
) -> None:
    owner = _owner()
    probing = asyncio.Event()

    async def exit_without_stamping(*_args: Any) -> None:
        probing.set()
        if early_exit:
            await runner.processes[-1].stop()
            raise ConnectionError("fixture exited before the first socket probe")
        await asyncio.Future[None]()

    monkeypatch.setattr(owner, "_wait_ready", exit_without_stamping)
    operation = asyncio.create_task(owner.establish())
    await asyncio.wait_for(probing.wait(), 2)
    if early_exit:
        with pytest.raises(RedactedSSHConnectionError):
            await operation
    else:
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation
    proc = runner.processes[-1]
    assert proc.returncode == 0 and not proc.path.parent.exists()
    assert not owner.cleanup_pending


@pytest.mark.asyncio
async def test_tmp_root_with_ssh_escape_uses_safe_fallback(
    runner: _Runner, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="route\\escaped-") as root:
        suspect = Path(root)
        assert len(os.fsencode(suspect / "sf-xxxxxxxx" / "s")) <= 103
        monkeypatch.setattr(tempfile, "gettempdir", lambda: root)
        owner = _owner()
        endpoint = await owner.establish()
        try:
            path = runner.processes[-1].path
            assert path.parent.parent == Path("/tmp").resolve()
            assert list(suspect.iterdir()) == []
        finally:
            await owner.cancel(endpoint)


@pytest.mark.asyncio
async def test_substituted_socket_is_not_dialed_or_unlinked(runner: _Runner) -> None:
    owner = _owner()
    endpoint = await owner.establish()
    path = runner.processes[-1].path
    reserved = path.with_name("original")
    path.rename(reserved)
    path.symlink_to(reserved)
    try:
        with pytest.raises(RedactedSSHConnectionError, match="private forward connect"):
            await endpoint.connect(asyncio.get_running_loop(), asyncio.Protocol)
        with pytest.raises(RedactedSSHConnectionError):
            await owner.refresh(endpoint)
        assert path.is_symlink() and reserved.is_socket() and owner.cleanup_pending
        assert len(runner.calls) == 1
    finally:
        path.unlink()
        # Rename changes ctime; a moved pathname is not the admitted stamp.
        reserved.unlink()
        await owner.cancel(endpoint)


@pytest.mark.asyncio
@pytest.mark.parametrize("generated", [False, True])
async def test_remote_driver_uses_private_route_without_weakening_v2_auth(
    runner: _Runner, monkeypatch: pytest.MonkeyPatch, generated: bool,
) -> None:
    if sys.platform != "linux":
        pytest.skip("the v2 Host requires Linux identity")
    from test_far_side_client import _SECRET, _auth, _expected, _host
    from test_session_host_v2_auth import _LAUNCH
    from test_session_host_v2_shutdown import _subreaper
    from agent_bridge.core_v2 import mesh_profile

    _subreaper(monkeypatch, set())
    release_holders = [Mock(), Mock()]
    hold_forward = Mock(side_effect=release_holders)
    proof = AsyncMock(wraps=mesh_profile.verify_forward_peer)
    monkeypatch.setattr(mesh_profile, "verify_forward_peer", proof)
    async with _host() as (host, remote_port):
        async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            receiver, sender = await asyncio.open_connection("127.0.0.1", remote_port)

            async def pump(stream: asyncio.StreamReader, dest: asyncio.StreamWriter) -> None:
                while chunk := await stream.read(65536):
                    dest.write(chunk)
                    await dest.drain()

            tasks = [
                asyncio.create_task(pump(reader, sender)),
                asyncio.create_task(pump(receiver, writer)),
            ]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                for stream in (sender, writer):
                    stream.close()
                    with contextlib.suppress(OSError):
                        await stream.wait_closed()

        runner.handler = relay
        adapter = DriverRemoteVenueTransport(
            SimpleNamespace(
                boundary="ssh", ssh_config=lambda: SSHConfig(_ALIAS),
                requires_forward_identity=generated, hold_forward=hold_forward,
            ),
            venue_id="fixture", child_argv=["fixture"], secret_lookup=lambda *_: _SECRET,
        )
        expected = _expected(remote_port)
        reg = HostRegistration(
            "sid-1", _LAUNCH, remote_port, expected.host_pid,
            int(expected.host_start_ticks), expected.boot_id,
        )
        tunnel = await adapter.open_tunnel(reg)
        try:
            endpoint, port = tunnel_dial(tunnel)
            assert isinstance(endpoint, UnixEndpoint) and port is None
            rejected = await far_side_client.inspect(endpoint, None, _auth("f0" * 32), expected)
            assert rejected["state"] == "rejected"
            assert (await far_side_client.inspect(endpoint, None, _auth(), expected))["state"] == "responsive"
            attached = await far_side_client.open_attach(
                endpoint, None, _auth(), expected, last_acked=0,
            )
            await attached.client.close()
            assert attached.hello.child_pid == host.child_pid
        finally:
            await tunnel.close()
        assert await adapter.stop_host(reg)
        assert proof.await_count == hold_forward.call_count == (2 if generated else 0)
        if generated:
            for call, release in zip(proof.await_args_list, release_holders, strict=True):
                selected, local_port = tunnel_dial(call.args[0])
                assert isinstance(selected, UnixEndpoint) and local_port is None
                release.assert_called_once()
        assert all(process.returncode == 0 for process in runner.processes)
        assert all(not process.path.parent.exists() for process in runner.processes)
        assert (await far_side_client.inspect(endpoint, None, _auth(), expected))["state"] == "unavailable"
        with pytest.raises(far_side_v2.FarSideError, match="unavailable"):
            await far_side_client.open_attach(endpoint, None, _auth(), expected, last_acked=0)
