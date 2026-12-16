"""Opt-in actual disposable-account OpenSSH forwarding, never production enrollment."""

import asyncio
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import BinaryIO, TYPE_CHECKING, cast
from collections.abc import Iterator

import pytest

from agent_ssh_service.config import Document, ServiceConfig
from agent_ssh_service.relay import AccountLookup, NativeRelay, PosixOperations
from agent_ssh_service.store import DirectoryStore

if TYPE_CHECKING:
    from services.ssh.tests.conftest import document
    from services.ssh.tests.test_relay_native import wait_ready
else:
    from conftest import document
    from test_relay_native import wait_ready

pytestmark = pytest.mark.skipif(
    sys.platform != "linux"
    or os.environ.get("SSH_SERVICE_NATIVE_ACCEPTANCE") != "1",
    reason="Select native acceptance only in an explicitly disposable Linux account",
)


def free_port() -> int:
    import socket

    with socket.socket() as endpoint:
        endpoint.bind(("127.0.0.1", 0))
        return cast(int, endpoint.getsockname()[1])


def generate(root: Path, name: str) -> str:
    from agent_procutil.owned_process import run_caller_owned

    result = run_caller_owned(
        [cast(str, shutil.which("ssh-keygen")), "-q", "-t", "ed25519", "-N", "", "-f", str(root / name)],
        timeout=10, max_stdout_bytes=4096, max_stderr_bytes=4096,
    )
    assert result.returncode == 0
    return " ".join((root / (name + ".pub")).read_text().split()[:2])


@contextmanager
def client(root: Path, selected: Document, name: str, *forwards: str) -> Iterator[tuple[subprocess.Popen[bytes], BinaryIO]]:
    from agent_procutil import no_window_kwargs
    from agent_procutil.native_child import NativeChildCustody

    with (root / (name + ".log")).open("w+b") as output:
        process = subprocess.Popen([
            cast(str, shutil.which("ssh")), "-F", "/dev/null", "-N", "-T", "-v",
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=5",
            "-o", "ExitOnForwardFailure=yes", "-o", "ControlMaster=no",
            "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "UserKnownHostsFile=" + str(root / "known_hosts"),
            "-i", str(root / name), "-p", str(selected["port"]),
            *forwards, selected["user"] + "@127.0.0.1",
        ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=output,
            cwd=root, start_new_session=True, **no_window_kwargs())
        custody = NativeChildCustody(process.pid)
        try:
            yield process, output
        finally:
            process.returncode = custody.retire()


async def authenticated(process: subprocess.Popen[bytes], output: BinaryIO, *, refused: bool = False) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        output.seek(0)
        text = output.read(65536).decode("utf-8", errors="replace")
        exited = cast(PosixOperations, os).waitid(
            cast(PosixOperations, os).P_PID, process.pid,
            cast(PosixOperations, os).WEXITED | cast(PosixOperations, os).WNOHANG | cast(PosixOperations, os).WNOWAIT)
        if refused:
            if exited is not None:
                assert "remote port forwarding failed" in text, text
                return
        else:
            assert exited is None, text
            if "Authenticated to " in text:
                return
        await asyncio.sleep(0.02)
    pytest.fail("Native SSH did not reach its finite authentication outcome: " + text)


async def payload(port: int, expected: bytes) -> None:
    reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
    try:
        writer.write(expected)
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(len(expected)), 5) == expected
    finally:
        writer.close()
        await writer.wait_closed()


async def test_real_distinct_keys_reverse_forward_peer_route_and_denied_bind() -> None:
    import pwd

    assert cast(PosixOperations, os).geteuid() != 0, "Native acceptance must run as its actual non-root login account"
    assert all(shutil.which(name) for name in ("ssh", "sshd", "ssh-keygen"))
    assert Path("/run/sshd").is_dir()
    account = cast(AccountLookup, pwd).getpwuid(cast(PosixOperations, os).geteuid())
    # StrictModes checks the complete authorization path. This explicitly selected
    # disposable account owns the finite test directory; no existing SSH file is read.
    with tempfile.TemporaryDirectory(prefix=".ce-ssh-native-", dir=account.pw_dir) as temporary:
        root = Path(temporary)
        state = root / "state"
        state.mkdir(mode=0o700)
        value = document(state)
        ports: list[int] = []
        while len(set(ports)) != 6:
            ports = [free_port() for _ in range(6)]
        for index, row in enumerate(value["bindings"]):
            row["reverse_port"] = ports[index]
        selected = {
            "sshd": str(Path(cast(str, shutil.which("sshd"))).resolve()),
            "ssh_keygen": str(Path(cast(str, shutil.which("ssh-keygen"))).resolve()),
            "host_key_file": str(root / "relay-host"),
            "host_public_key": generate(root, "relay-host"),
            "listen_host": "127.0.0.1", "port": ports[2], "user": account.pw_name,
        }
        value["relay"] = selected
        store = DirectoryStore(ServiceConfig.from_dict(value))
        for index, row in enumerate(value["bindings"]):
            store.enroll(row["principal"], {
                "request_id": "native-join-" + str(index),
                "machine": row["machine"], "environment": row["environment"], "generation": 1,
                "public_key": generate(root, "login-" + str(index)),
                "host_key": generate(root, "target-host-" + str(index)),
                "relay_public_key": generate(root, "relay-" + str(index)),
            })
        (root / "known_hosts").write_text(
            f'[127.0.0.1]:{ports[2]} {selected["host_public_key"]}\n', encoding="ascii",
        )
        relay = NativeRelay(store)
        stop, ready = asyncio.Event(), asyncio.Event()
        owner = asyncio.create_task(relay.run(stop, ready))

        async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                data = await reader.read(256)
                writer.write(data)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(echo, "127.0.0.1", ports[5])
        try:
            await wait_ready(owner, ready)
            with client(root, selected, "relay-0",
                        "-R", f"127.0.0.1:{ports[0]}:127.0.0.1:{ports[5]}") as first:
                await authenticated(*first)
                with client(root, selected, "relay-1",
                            "-L", f"127.0.0.1:{ports[3]}:127.0.0.1:{ports[0]}") as second:
                    await authenticated(*second)
                    await payload(ports[3], b"owned-native-relay-payload")
                with client(root, selected, "relay-1",
                            "-R", f"127.0.0.1:{ports[4]}:127.0.0.1:{ports[5]}") as denied:
                    await authenticated(*denied, refused=True)
        finally:
            stop.set()
            await asyncio.wait_for(owner, 10)
            server.close()
            await server.wait_closed()
        assert cast(subprocess.Popen[bytes], relay.process).returncode is not None


async def _assert_local_forward_denied(
    port: int, output: BinaryIO,
) -> None:
    reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 5)
    try:
        writer.write(b"denied-forward-probe")
        await writer.drain()
        data = await asyncio.wait_for(reader.read(64), 5)
        assert data == b"", f"expected server-side denial EOF, got {data!r}"
    except ConnectionError:
        pass
    finally:
        writer.close()
        await writer.wait_closed()
    deadline = time.monotonic() + 5
    text = ""
    while time.monotonic() < deadline:
        output.seek(0)
        text = output.read(65536).decode("utf-8", errors="replace")
        if "administratively prohibited" in text or "open failed" in text:
            return
        await asyncio.sleep(0.02)
    pytest.fail("Expected server-side local-forward denial in ssh stderr: " + text)


async def test_real_directional_keys_enforce_client_only_and_inbound_only_isolation() -> None:
    import pwd

    assert cast(PosixOperations, os).geteuid() != 0, "Native acceptance must run as its actual non-root login account"
    assert all(shutil.which(name) for name in ("ssh", "sshd", "ssh-keygen"))
    assert Path("/run/sshd").is_dir()
    account = cast(AccountLookup, pwd).getpwuid(cast(PosixOperations, os).geteuid())
    with tempfile.TemporaryDirectory(prefix=".ce-ssh-native-dir-", dir=account.pw_dir) as temporary:
        root = Path(temporary)
        state = root / "state"
        state.mkdir(mode=0o700)
        value = document(state)
        ports: list[int] = []
        while len(set(ports)) != 7:
            ports = [free_port() for _ in range(7)]
        # worker-a: client-only (outbound-only, reverse_port=None); worker-b: inbound-only.
        value["policy"]["machines"][0].update(role="client-only", inbound=False, outbound=True)
        value["bindings"][0]["reverse_port"] = None
        value["policy"]["machines"][1].update(inbound=True, outbound=False)
        value["bindings"][1]["reverse_port"] = ports[0]
        selected = {
            "sshd": str(Path(cast(str, shutil.which("sshd"))).resolve()),
            "ssh_keygen": str(Path(cast(str, shutil.which("ssh-keygen"))).resolve()),
            "host_key_file": str(root / "relay-host"),
            "host_public_key": generate(root, "relay-host"),
            "listen_host": "127.0.0.1", "port": ports[2], "user": account.pw_name,
        }
        value["relay"] = selected
        store = DirectoryStore(ServiceConfig.from_dict(value))
        store.enroll(value["bindings"][0]["principal"], {
            "request_id": "native-dir-0",
            "machine": value["bindings"][0]["machine"],
            "environment": value["bindings"][0]["environment"],
            "generation": 1,
            "public_key": generate(root, "login-0"),
            "host_key": None,
            "relay_public_key": generate(root, "relay-0"),
        })
        store.enroll(value["bindings"][1]["principal"], {
            "request_id": "native-dir-1",
            "machine": value["bindings"][1]["machine"],
            "environment": value["bindings"][1]["environment"],
            "generation": 1,
            "public_key": generate(root, "login-1"),
            "host_key": generate(root, "target-host-1"),
            "relay_public_key": generate(root, "relay-1"),
        })
        (root / "known_hosts").write_text(
            f'[127.0.0.1]:{ports[2]} {selected["host_public_key"]}\n', encoding="ascii",
        )
        relay = NativeRelay(store)
        stop, ready = asyncio.Event(), asyncio.Event()
        owner = asyncio.create_task(relay.run(stop, ready))

        async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                data = await reader.read(256)
                writer.write(data)
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(echo, "127.0.0.1", ports[5])
        try:
            await wait_ready(owner, ready)
            # Inbound-only worker-b can bind its own reverse listener.
            with client(root, selected, "relay-1",
                        "-R", f"127.0.0.1:{ports[0]}:127.0.0.1:{ports[5]}") as inbound_peer:
                await authenticated(*inbound_peer)
                # Client-only worker-a can open a local forward to worker-b's port.
                with client(root, selected, "relay-0",
                            "-L", f"127.0.0.1:{ports[3]}:127.0.0.1:{ports[0]}") as client_open:
                    await authenticated(*client_open)
                    await payload(ports[3], b"directional-client-only-payload")
                # Client-only worker-a cannot create reverse listeners on loopback or sentinel.
                for denied_spec in (
                    f"127.0.0.1:{ports[1]}:127.0.0.1:{ports[5]}",
                    f"deny.invalid:1:127.0.0.1:{ports[5]}",
                ):
                    with client(root, selected, "relay-0", "-R", denied_spec) as denied_listen:
                        await authenticated(*denied_listen, refused=True)
                # Inbound-only worker-b cannot open local forwarding channels (checked on connect).
                for local_port, target_spec in (
                    (ports[4], f"127.0.0.1:{ports[0]}"),
                    (ports[6], "deny.invalid:1"),
                ):
                    with client(root, selected, "relay-1",
                                "-L", f"127.0.0.1:{local_port}:{target_spec}") as denied_open:
                        await authenticated(*denied_open)
                        await _assert_local_forward_denied(local_port, denied_open[1])
        finally:
            stop.set()
            await asyncio.wait_for(owner, 10)
            server.close()
            await server.wait_closed()
        assert cast(subprocess.Popen[bytes], relay.process).returncode is not None
