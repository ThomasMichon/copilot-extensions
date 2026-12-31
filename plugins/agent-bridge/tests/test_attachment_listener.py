"""Use real native peer/grant transport while preserving the original host."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest
from agent_remote_driver.session_host.host_auth import HostAuth
from agent_remote_driver.session_host.host import SessionHost
from zdd import diagnostics, routing
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError
from zdd.private_unix import UnixChannel, UnixListener
from zdd.routing import Endpoint

from agent_bridge.session_host.attachment_listener import serve_registered_attachment
from agent_bridge.session_host.private_attachment import AttachmentOperation, PrivateAttachment, _self
from test_runtime_controls import publish

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux native private channels")

_CLIENT = """
import sys, time
from contextlib import closing
from pathlib import Path
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, read_frame, write_frame
from zdd.private_unix import connect
path = Path(sys.argv[1])
deadline = Deadline(3)
grant = sys.stdin.readline().strip()
try:
    while not path.is_socket():
        time.sleep(deadline.wait_slice())
    with closing(connect(path, PeerIdentity(int(sys.argv[2]), sys.argv[3], sys.argv[4]), deadline)) as channel:
        write_frame(channel, {"grant": grant}, deadline)
        reply = read_frame(channel, deadline)
        assert isinstance(reply.get("ticket"), str) and len(reply["ticket"]) == 64
        print("reserved")
except PrivateIPCError:
    print("refused")
"""


@pytest.mark.parametrize("case", [
    "match", "other-grant", "cancel", "locked-timeout", "locked-cancel", "public-directory", "host-drift",
    "queued-timeout", "queued-cancel", "repeated-cancel",
])
def test_native_listener_consumes_only_its_registered_attachment_grant(
    case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def scenario(root: Path) -> None:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import sys; sys.stdin.buffer.read()", env={"PATH": os.defpath},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        host = SessionHost(process, unexpected_reap_seconds=0)
        attachment = PrivateAttachment(host, root, "a" * 64, "fixture-session", acp_wire_boundary=True)
        directory = root / "controls"
        directory.mkdir(mode=0o700)
        address = directory / "attachment.sock"
        current = _self()
        await host.serve()
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _CLIENT, str(address), str(current.pid), current.start_time, current.principal,
            env={"PATH": os.defpath, "PYTHONPATH": os.pathsep.join(sys.path), "PYTHONDONTWRITEBYTECODE": "1"},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        service: asyncio.Task[None] | None = None
        holder: asyncio.Task[None] | None = None
        busy: asyncio.Future[bool] | None = None
        release = threading.Event()
        released = threading.Event()
        attempted = threading.Event()
        try:
            birth = diagnostics.process_start_time(child.pid)
            assert birth
            peer = PeerIdentity(child.pid, birth, current.principal)
            frontend = Endpoint("127.0.0.1", 12345, child.pid, "fixture", 1, birth)
            publish(root, frontend)
            grant = attachment.register(peer, frontend, AttachmentOperation.RESERVE, Deadline(5))
            second = attachment.register(peer, frontend, AttachmentOperation.RESERVE, Deadline(5))
            if case in ("public-directory", "host-drift"):
                if case == "public-directory":
                    directory.chmod(0o755)
                else:
                    host._attachment_epoch += 1
                try:
                    with pytest.raises(PrivateIPCError, match="authority"):
                        await serve_registered_attachment(attachment, address, grant, timeout=1)
                finally:
                    if case == "public-directory":
                        directory.chmod(0o700)
                    else:
                        host._attachment_epoch -= 1
                assert not address.exists() and grant not in attachment._grants and second in attachment._grants
                assert host.child_alive and attachment._stage is None
                with pytest.raises(PrivateIPCError, match="authority"):
                    await serve_registered_attachment(attachment, address, grant, timeout=1)
                return
            if case.startswith("locked"):
                acquired = threading.Event()
                original_lock = routing.routing_lock

                @contextmanager
                def observed_lock(config_dir: str | os.PathLike[str], *, deadline: float) -> Iterator[None]:
                    attempted.set()
                    with original_lock(config_dir, deadline=deadline):
                        yield

                def hold_lock() -> None:
                    with original_lock(root, deadline=time.monotonic() + 2):
                        acquired.set()
                        assert attempted.wait(2)
                        release.wait(2)
                    released.set()

                monkeypatch.setattr(routing, "routing_lock", observed_lock)
                holder = asyncio.create_task(asyncio.to_thread(hold_lock))
                assert await asyncio.to_thread(acquired.wait, 2)
            if case.startswith("queued"):
                loop = asyncio.get_running_loop()
                loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
                busy = loop.run_in_executor(None, release.wait, 4)
            if case == "repeated-cancel":
                original_accept = UnixListener.accept

                def observed_accept(
                    listener: UnixListener, deadline: Deadline, *, expected: PeerIdentity | None = None,
                ) -> UnixChannel:
                    attempted.set()
                    assert release.wait(3)
                    return original_accept(listener, deadline, expected=expected)

                monkeypatch.setattr(UnixListener, "accept", observed_accept)
            timeout = {"queued-timeout": 0.25, "locked-timeout": 1.0}.get(case, 2.0)
            service = asyncio.create_task(serve_registered_attachment(attachment, address, grant, timeout=timeout))
            if case in ("cancel", "queued-cancel", "queued-timeout", "repeated-cancel"):
                async def wait_for_socket() -> None:
                    while not address.is_socket() or (case == "repeated-cancel" and not attempted.is_set()):
                        await asyncio.sleep(.005)
                await asyncio.wait_for(wait_for_socket(), 2)
                if case == "repeated-cancel":
                    service.cancel()
                    await asyncio.sleep(0)
                    service.cancel()
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    assert not service.done() and address.exists()
                    release.set()
                elif case != "queued-timeout":
                    service.cancel()
                ready, _ = await asyncio.wait({service}, timeout=1)
                assert ready == {service}
                if case == "queued-timeout":
                    with pytest.raises(PrivateIPCError, match="deadline"):
                        await service
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await service
            elif case == "locked-cancel":
                assert child.stdin is not None
                child.stdin.write(f"{grant}\n".encode())
                await child.stdin.drain()
                assert await asyncio.to_thread(attempted.wait, 2)
                assert not release.is_set()
                service.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await service
                assert attachment._stage is None and not released.is_set()
            else:
                token = second if case == "other-grant" else grant
                output, error = await asyncio.wait_for(child.communicate(f"{token}\n".encode()), 5)
                assert child.returncode == 0, error
                if case == "match":
                    await service
                    assert output == b"reserved\n" and attachment._stage is not None
                else:
                    with pytest.raises(PrivateIPCError, match="deadline" if case == "locked-timeout" else "authority"):
                        await service
                    assert output == b"refused\n" and attachment._stage is None
                    if case == "locked-timeout":
                        assert attempted.is_set() and not released.is_set()
            assert not address.exists() and grant not in attachment._grants and second in attachment._grants
            assert host.child_alive and host._front is None and attachment._owner is None
        finally:
            release.set()
            if busy is not None:
                await busy
            if holder is not None:
                await holder
            if service is not None and not service.done():
                service.cancel()
                await asyncio.gather(service, return_exceptions=True)
            if child.returncode is None:
                child.kill()
                await asyncio.wait_for(child.communicate(), 3)
            await host.close()
            if process.returncode is None:
                process.kill()
            await asyncio.wait_for(process.communicate(), 3)

    with tempfile.TemporaryDirectory(prefix="attachment-native-", dir="/tmp") as name:
        asyncio.run(scenario(Path(name)))


def test_v2_authenticated_host_refuses_private_attachment_before_binding(tmp_path: Path) -> None:
    async def scenario() -> None:
        auth = HostAuth(b"\x01" * 32, "fixture-session", "a" * 32)
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import sys; sys.stdin.buffer.read()", env={"PATH": os.defpath},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        host = SessionHost(process, lifetime_policy="acp", v2_auth=auth)
        try:
            with pytest.raises(PrivateIPCError, match="authority"):
                PrivateAttachment(host, tmp_path, "b" * 64, "fixture-session", acp_wire_boundary=True)
            assert host._private_attachment is None and host._private_acp_boundary is None
            assert host._v2_auth is auth and host.child_alive
        finally:
            await host.close()
            if process.returncode is None:
                await asyncio.wait_for(process.communicate(), 3)

    asyncio.run(scenario())
