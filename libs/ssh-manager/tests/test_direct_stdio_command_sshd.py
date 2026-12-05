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

from ssh_manager.config_sources import SSHConfig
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


@pytest.mark.asyncio
async def test_direct_client_keeps_its_forward_after_manager_teardown(
    tmp_path: Path,
) -> None:
    sshd, keygen, ssh = _tools()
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
    (tmp_path / "ssh_config").write_text(
        f"Host target\n  HostName 127.0.0.1\n  Port {port}\n  User {getpass.getuser()}\n"
        f"  IdentityFile {tmp_path / 'client'}\n  IdentitiesOnly yes\n"
        "  IdentityAgent none\n  StrictHostKeyChecking no\n"
        f"  UserKnownHostsFile {tmp_path / 'known_hosts'}\n"
        "  GlobalKnownHostsFile none\n  LogLevel ERROR\n",
        encoding="ascii",
    )
    async with contextlib.AsyncExitStack() as cleanup:
        # Every resource registers its cleanup as soon as it exists, so a failed
        # setup step still stops the server and closes the log.
        log = cleanup.enter_context((tmp_path / "sshd.log").open("wb"))
        server = subprocess.Popen(
            [sshd, "-D", "-e", "-f", str(tmp_path / "sshd_config")],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log,
        )
        cleanup.callback(_stop_server, server)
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

        async def listening() -> bool:
            assert server.poll() is None, (tmp_path / "sshd.log").read_text()
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True

        await _until(listening)
        source = _Source(SSHConfig(host_alias="target", config_file=str(tmp_path / "ssh_config")))
        await manager.ensure_connected(
            "target", source, port_forwards=[f"-R {master_listener}:127.0.0.1:{master_port}"],
        )
        await _until(lambda: _equal(_banner(master_listener), b"master\n"))

        with pytest.raises(ValueError, match="reuses a listener reserved"):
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
