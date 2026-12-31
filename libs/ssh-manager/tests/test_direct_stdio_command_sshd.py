"""A self-contained stdio client keeps its own forward after manager teardown.

Runs a real, unprivileged OpenSSH server on loopback, so the "remote" listener
of every ``-R`` forward is a local port the test can dial.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
import getpass
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

import pytest

from ssh_manager.config_sources import SSHConfig, SSHProfileSource
from ssh_manager.forward_failure import failed_requested_forwards, remote_forward_failures
from ssh_manager.manager import ConnectionManager
from ssh_manager.platform import MultiplexMode, PlatformInfo

# ssh appends a 17-character suffix to the ControlPath while binding it.
_SOCKET_ROOM = 108 - 17 - len("/s/target-") - 12


class _Source:
    def __init__(self, config: SSHConfig) -> None:
        self._config = config

    def get_ssh_config(self) -> SSHConfig:
        return self._config

    def refresh(self) -> SSHConfig:
        return self._config


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def _banner(port: int) -> bytes:
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection("127.0.0.1", port), timeout=2,
    )
    try:
        return await asyncio.wait_for(reader.readline(), timeout=2)
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()


async def _until(check: Callable[[], Awaitable[bool]], *, timeout: float = 15) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        try:
            if await check():
                return
        except (OSError, asyncio.TimeoutError):
            pass
        assert asyncio.get_running_loop().time() < deadline, "condition never held"
        await asyncio.sleep(0.1)


async def _serve(text: bytes) -> tuple[asyncio.Server, int]:
    async def answer(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(text)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    return server, int(server.sockets[0].getsockname()[1])


def _tools() -> tuple[str, str, str]:
    if sys.platform == "win32":
        pytest.skip("POSIX OpenSSH server fixture")
    found = [shutil.which(name) for name in ("sshd", "ssh-keygen", "ssh")]
    if not all(found) or os.geteuid() == 0:
        pytest.skip("An unprivileged OpenSSH server, client and key generator are required")
    sshd, keygen, ssh = (str(path) for path in found)
    return sshd, keygen, ssh


def _profile(tmp_path: Path, alias: str, port: int, extra: str = "") -> str:
    return (
        f"Host {alias}\n  HostName 127.0.0.1\n  Port {port}\n  User {getpass.getuser()}\n"
        f"  IdentityFile {tmp_path / 'client'}\n  IdentitiesOnly yes\n"
        "  IdentityAgent none\n  StrictHostKeyChecking no\n"
        f"  UserKnownHostsFile {tmp_path / 'known_hosts'}\n"
        f"  GlobalKnownHostsFile none\n  LogLevel ERROR\n{extra}"
    )


async def _start_server(
    tmp_path: Path, sshd: str, keygen: str, cleanup: contextlib.AsyncExitStack,
) -> int:
    """An unprivileged sshd on loopback; returns its port once it listens."""
    if len(str(tmp_path)) > _SOCKET_ROOM:
        pytest.skip("The temporary directory is too long for a ControlPath socket")
    for name in ("host", "client"):
        subprocess.run(
            [keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / name)],
            check=True, capture_output=True, timeout=10,
        )
    (tmp_path / "authorized_keys").write_bytes((tmp_path / "client.pub").read_bytes())
    port = _free_port()
    (tmp_path / "sshd_config").write_text(
        f"Port {port}\nListenAddress 127.0.0.1\nHostKey {tmp_path / 'host'}\n"
        f"PidFile none\nAuthorizedKeysFile {tmp_path / 'authorized_keys'}\n"
        "StrictModes no\nUsePAM no\nPasswordAuthentication no\n"
        "KbdInteractiveAuthentication no\nPubkeyAuthentication yes\n"
        "AllowTcpForwarding yes\nGatewayPorts no\nPermitTTY no\n",
        encoding="ascii",
    )
    # Every resource registers its cleanup as soon as it exists, so a failed
    # setup step still stops the server and closes the log.
    log = cleanup.enter_context((tmp_path / "sshd.log").open("wb"))
    server = subprocess.Popen(
        [sshd, "-D", "-e", "-f", str(tmp_path / "sshd_config")],
        stdin=subprocess.DEVNULL, stdout=log, stderr=log,
    )
    cleanup.callback(_stop_server, server)

    async def listening() -> bool:
        assert server.poll() is None, (tmp_path / "sshd.log").read_text()
        with socket.create_connection(("127.0.0.1", port), timeout=0.2):
            return True

    await _until(listening)
    return port


@pytest.mark.asyncio
async def test_confirmed_forward_serves_before_the_stdio_channel_opens(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    sshd, keygen, _ = _tools()
    root = tmp_path_factory.getbasetemp() / "confirm"
    root.mkdir()
    async with contextlib.AsyncExitStack() as cleanup:
        port = await _start_server(root, sshd, keygen, cleanup)
        listener, local_port = await _serve(b"owned forward\n")
        cleanup.push_async_callback(_close_listener, listener)
        profile = root / "ssh_config"
        profile.write_text(_profile(root, "target", port), encoding="ascii")
        manager = ConnectionManager(PlatformInfo(MultiplexMode.CONTROL_MASTER, root / "s", 108))
        cleanup.push_async_callback(manager.disconnect_all)
        source = SSHProfileSource(host_alias="target", config_file=str(profile))
        remote_port = _free_port()
        forwards = [f"-R 127.0.0.1:{remote_port}:127.0.0.1:{local_port}"]
        info = await manager.ensure_connected(
            "target", source, forwards, confirm_session_remote_forwards=True,
        )
        assert await _banner(remote_port) == b"owned forward\n"
        proc = await manager.open_stdio_channel(
            "target", "cat", required_session_forwards=forwards,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(b"channel\n"), timeout=5)
        assert proc.returncode == 0 and stdout == b"channel\n"

        moved_socket = info.socket_path.with_name("temporarily-hidden")
        info.socket_path.rename(moved_socket)
        try:
            assert await _banner(remote_port) == b"owned forward\n"
            refused = await manager.open_stdio_channel(
                "target", "cat", required_session_forwards=forwards,
            )
            stdout, _ = await asyncio.wait_for(refused.communicate(b"must not echo\n"), timeout=5)
            assert refused.returncode != 0 and stdout == b""
            assert info.master_process is not None and info.master_process.returncode is None
        finally:
            moved_socket.rename(info.socket_path)


@pytest.mark.asyncio
async def test_direct_client_keeps_its_forward_after_manager_teardown(
    tmp_path: Path,
) -> None:
    sshd, keygen, _ = _tools()
    async with contextlib.AsyncExitStack() as cleanup:
        port = await _start_server(tmp_path, sshd, keygen, cleanup)
        (tmp_path / "ssh_config").write_text(
            _profile(tmp_path, "target", port), encoding="ascii",
        )
        platform = PlatformInfo(
            mode=MultiplexMode.CONTROL_MASTER, socket_dir=tmp_path / "s", max_socket_path=108,
        )
        manager = ConnectionManager(platform=platform)
        cleanup.push_async_callback(manager.disconnect_all)
        master_target, master_port = await _serve(b"master\n")
        cleanup.push_async_callback(_close_listener, master_target)
        own_target, own_port = await _serve(b"client\n")
        cleanup.push_async_callback(_close_listener, own_target)
        master_listener, own_listener = _free_port(), _free_port()
        clients: list[asyncio.subprocess.Process] = []
        cleanup.push_async_callback(_reap_clients, clients)
        source = _Source(SSHConfig(host_alias="target", config_file=str(tmp_path / "ssh_config")))
        await manager.ensure_connected(
            "target", source, port_forwards=[f"-R {master_listener}:127.0.0.1:{master_port}"],
        )
        await _until(lambda: _equal(_banner(master_listener), b"master\n"))

        with pytest.raises(ValueError, match="reuses a far-side port reserved"):
            await manager.direct_stdio_command(
                "target", "cat", port_forwards=[f"-R {master_listener}:127.0.0.1:{own_port}"],
            )
        argv, env = await manager.direct_stdio_command(
            "target", "cat", port_forwards=[f"-R {own_listener}:127.0.0.1:{own_port}"],
        )
        client = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env,
        )
        clients.append(client)
        await _until(lambda: _equal(_banner(own_listener), b"client\n"))

        await manager.disconnect_all()

        async def master_gone() -> bool:
            try:
                return await _banner(master_listener) != b"master\n"
            except (OSError, asyncio.TimeoutError):
                return True

        await _until(master_gone)
        assert client.returncode is None
        assert await _banner(own_listener) == b"client\n"
        assert client.stdin is not None and client.stdout is not None
        client.stdin.write(b"still here\n")
        await client.stdin.drain()
        assert await asyncio.wait_for(client.stdout.readline(), timeout=5) == b"still here\n"

        # A required forward that cannot be established ends the client loudly.
        await manager.ensure_connected("target", source)
        argv, env = await manager.direct_stdio_command(
            "target", "cat", port_forwards=[f"-R {own_listener}:127.0.0.1:{own_port}"],
        )
        refused = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env,
        )
        clients.append(refused)
        _, stderr = await asyncio.wait_for(refused.communicate(), timeout=15)
        assert refused.returncode != 0
        assert b"remote port forwarding failed" in stderr


@pytest.mark.asyncio
async def test_a_quiet_profile_still_reports_a_refused_forward(tmp_path: Path) -> None:
    """A far-side port another client holds ends the client with a readable refusal."""
    sshd, keygen, _ = _tools()
    async with contextlib.AsyncExitStack() as cleanup:
        port = await _start_server(tmp_path, sshd, keygen, cleanup)
        (tmp_path / "ssh_config").write_text(
            _profile(tmp_path, "target", port).replace("LogLevel ERROR", "LogLevel QUIET"),
            encoding="ascii",
        )
        platform = PlatformInfo(
            mode=MultiplexMode.CONTROL_MASTER, socket_dir=tmp_path / "s", max_socket_path=108,
        )
        manager = ConnectionManager(platform=platform)
        cleanup.push_async_callback(manager.disconnect_all)
        holder_target, holder_port = await _serve(b"holder\n")
        cleanup.push_async_callback(_close_listener, holder_target)
        listener = _free_port()
        clients: list[asyncio.subprocess.Process] = []
        cleanup.push_async_callback(_reap_clients, clients)
        source = _Source(SSHConfig(host_alias="target", config_file=str(tmp_path / "ssh_config")))
        await manager.ensure_connected("target", source)

        async def client(forward: str, stderr: int) -> asyncio.subprocess.Process:
            argv, env = await manager.direct_stdio_command(
                "target", "cat", port_forwards=[forward],
            )
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=stderr, env=env,
            )
            clients.append(proc)
            return proc

        holder = await client(
            f"-R {listener}:127.0.0.1:{holder_port}", asyncio.subprocess.DEVNULL,
        )
        await _until(lambda: _equal(_banner(listener), b"holder\n"))

        requested = f"-R {listener}:127.0.0.1:{_free_port()}"
        refused = await client(requested, asyncio.subprocess.PIPE)
        _, stderr = await asyncio.wait_for(refused.communicate(), timeout=15)
        assert refused.returncode == 255
        assert failed_requested_forwards(stderr, [requested]) == (requested,)
        assert [failure.fatal for failure in remote_forward_failures(stderr)] == [True]
        assert holder.returncode is None
        assert await _banner(listener) == b"holder\n"


@pytest.mark.asyncio
async def test_profile_forward_held_by_the_master_is_best_effort(tmp_path: Path) -> None:
    """A profile forward the master already binds does not end the client."""
    sshd, keygen, _ = _tools()
    async with contextlib.AsyncExitStack() as cleanup:
        port = await _start_server(tmp_path, sshd, keygen, cleanup)
        profile_target, profile_port = await _serve(b"profile\n")
        cleanup.push_async_callback(_close_listener, profile_target)
        own_target, own_port = await _serve(b"client\n")
        cleanup.push_async_callback(_close_listener, own_target)
        profile_listener, own_listener = _free_port(), _free_port()
        (tmp_path / "ssh_config").write_text(
            _profile(
                tmp_path, "target", port,
                f"  RemoteForward {profile_listener} 127.0.0.1:{profile_port}\n",
            ),
            encoding="ascii",
        )
        platform = PlatformInfo(
            mode=MultiplexMode.CONTROL_MASTER, socket_dir=tmp_path / "s", max_socket_path=108,
        )
        manager = ConnectionManager(platform=platform)
        cleanup.push_async_callback(manager.disconnect_all)
        clients: list[asyncio.subprocess.Process] = []
        cleanup.push_async_callback(_reap_clients, clients)
        source = _Source(SSHConfig(host_alias="target", config_file=str(tmp_path / "ssh_config")))
        await manager.ensure_connected("target", source)
        await _until(lambda: _equal(_banner(profile_listener), b"profile\n"))

        argv, env = await manager.direct_stdio_command(
            "target", "cat", port_forwards=[f"-R {own_listener}:127.0.0.1:{own_port}"],
        )
        client = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env,
        )
        clients.append(client)
        await _echo(client, b"ready\n")
        await _until(lambda: _equal(_banner(own_listener), b"client\n"))

        await manager.disconnect_all()
        assert client.returncode is None
        assert await _banner(own_listener) == b"client\n"
        await _echo(client, b"still here\n")


@pytest.mark.asyncio
async def test_routed_client_survives_the_managers_jump_host_master(tmp_path: Path) -> None:
    """A ProxyJump hop rides no ControlMaster the manager closes, or is refused."""
    sshd, keygen, ssh = _tools()
    async with contextlib.AsyncExitStack() as cleanup:
        port = await _start_server(tmp_path, sshd, keygen, cleanup)
        config = tmp_path / "ssh_config"
        config.write_text(
            _profile(tmp_path, "jump", port)
            + _profile(tmp_path, "routed", port, "  ProxyJump jump\n"),
            encoding="ascii",
        )
        platform = PlatformInfo(
            mode=MultiplexMode.CONTROL_MASTER, socket_dir=tmp_path / "s", max_socket_path=108,
        )
        manager = ConnectionManager(platform=platform)
        cleanup.push_async_callback(manager.disconnect_all)
        clients: list[asyncio.subprocess.Process] = []
        cleanup.push_async_callback(_reap_clients, clients)

        async def started(
            *argv: str, env: dict[str, str] | None = None,
        ) -> asyncio.subprocess.Process:
            client = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, env=env,
            )
            clients.append(client)
            await _echo(client, b"ready\n")
            return client

        def source(alias: str) -> _Source:
            return _Source(SSHConfig(host_alias=alias, config_file=str(config)))

        # The manager's own master for the jump host, in its private directory.
        jump = await manager.ensure_connected("jump", source("jump"))
        assert jump.socket_path.parent == tmp_path / "s"
        # A hop whose configuration points into that directory would ride it.
        with config.open("a", encoding="ascii") as profile:
            profile.write(
                _profile(tmp_path, "jumpmux", port, f"  ControlPath {jump.socket_path}\n")
                + _profile(tmp_path, "riding", port, "  ProxyJump jumpmux\n"),
            )
        await manager.ensure_connected("routed", source("routed"))
        await manager.ensure_connected("riding", source("riding"))

        with pytest.raises(ValueError, match="multiplex over a connection this manager owns"):
            await manager.direct_stdio_command("riding", "cat")
        argv, env = await manager.direct_stdio_command("routed", "cat")
        independent = await started(*argv, env=env)
        # Control: the refused route really rides the manager's jump master.
        riding = await started(ssh, "-F", str(config), "-T", "-o", "BatchMode=yes", "riding", "cat")

        await manager.disconnect_all()
        await asyncio.wait_for(riding.wait(), timeout=15)
        assert not jump.socket_path.exists()
        assert independent.returncode is None
        await _echo(independent, b"still here\n")


async def _echo(client: asyncio.subprocess.Process, line: bytes) -> None:
    assert client.stdin is not None and client.stdout is not None
    client.stdin.write(line)
    await client.stdin.drain()
    assert await asyncio.wait_for(client.stdout.readline(), timeout=15) == line


def _stop_server(server: subprocess.Popen[bytes]) -> None:
    server.terminate()
    try:
        server.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            server.wait(timeout=10)


async def _close_listener(listener: asyncio.Server) -> None:
    listener.close()
    await listener.wait_closed()


async def _reap_clients(clients: list[asyncio.subprocess.Process]) -> None:
    for proc in clients:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


async def _equal(value: Awaitable[bytes], expected: bytes) -> bool:
    return await value == expected
