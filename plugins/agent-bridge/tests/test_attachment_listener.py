"""Use real native peer/grant transport while preserving the original host."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import pytest
from agent_remote_driver.session_host.host import SessionHost
from zdd import diagnostics
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError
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


@pytest.mark.parametrize("case", ["match", "other-grant", "cancel"])
def test_native_listener_consumes_only_its_registered_attachment_grant(case: str) -> None:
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
        try:
            birth = diagnostics.process_start_time(child.pid)
            assert birth
            peer = PeerIdentity(child.pid, birth, current.principal)
            frontend = Endpoint("127.0.0.1", 12345, child.pid, "fixture", 1, birth)
            publish(root, frontend)
            grant = attachment.register(peer, frontend, AttachmentOperation.RESERVE, Deadline(3))
            second = attachment.register(peer, frontend, AttachmentOperation.RESERVE, Deadline(3))
            service = asyncio.create_task(serve_registered_attachment(attachment, address, grant, timeout=2))
            if case == "cancel":
                async def wait_for_socket() -> None:
                    while not address.is_socket():
                        await asyncio.sleep(.005)
                await asyncio.wait_for(wait_for_socket(), 2)
                service.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await service
            else:
                token = grant if case == "match" else second
                output, error = await asyncio.wait_for(child.communicate(f"{token}\n".encode()), 5)
                assert child.returncode == 0, error
                if case == "match":
                    await service
                    assert output == b"reserved\n" and attachment._stage is not None
                else:
                    with pytest.raises(PrivateIPCError, match="authority"):
                        await service
                    assert output == b"refused\n" and attachment._stage is None
            assert not address.exists() and grant not in attachment._grants and second in attachment._grants
            assert host.child_alive and host._front is None and attachment._owner is None
        finally:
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
