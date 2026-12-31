"""Verify exact-stop custody after the process owning its Linux forward dies."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import textwrap
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

import pytest
from test_core_v2_end_retirement import reopen_facade as _reopen_facade
from test_core_v2_routes import _FakeTransport

from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.core_v2.stop_forward_custody import stop_forward_absent
from agent_bridge.core_v2.transports import HostRegistration, TransportUnavailableError
from agent_bridge.db import Database

reopen_facade = _reopen_facade

_OWNER_PROGRAM = """
import asyncio
import json
import os
import sys
from pathlib import Path

from ssh_manager import PrivateUnixForward, SSHConfig
from ssh_manager import local_endpoint, private_forward
from agent_bridge.core_v2.stop_forward_custody import capture_stop_forward
from agent_bridge.core_v2.transports import UnixForwardTunnel

forward_program = sys.argv[1]
local_endpoint._trusted_temporary_root = lambda: Path(sys.argv[2])
private_forward.build_forward_ssh_args = lambda _config, _port, _remote, **kwargs: [
    sys.executable, forward_program, os.fspath(kwargs["_unix_lease"].path),
]

async def owner():
    forward = PrivateUnixForward(SSHConfig(host_alias="unused-fixture"), 10000, caller_owned=True)
    tunnel = UnixForwardTunnel(forward)
    await tunnel.establish()
    print(json.dumps(capture_stop_forward(tunnel)), flush=True)
    await asyncio.Event().wait()

asyncio.run(owner())
"""

_FORWARD_PROGRAM = """
import os
import socket
import sys

os.umask(0o077)
with socket.socket(socket.AF_UNIX) as server:
    server.bind(sys.argv[1])
    server.listen()
    while True:
        connection, _ = server.accept()
        connection.close()
"""


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="Linux caller-owned native process custody")
async def test_crashed_bridge_stop_forward_settles_before_releasing_assignment(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    program = tmp_path / "fake_forward.py"
    program.write_text(textwrap.dedent(_FORWARD_PROGRAM), encoding="utf-8")
    sockets = tempfile.TemporaryDirectory(prefix="bridge-stop-fixture-", dir="/tmp")
    owner = None
    try:
        owner = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _OWNER_PROGRAM, str(program), sockets.name,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        assert owner.stdout is not None
        line = await asyncio.wait_for(owner.stdout.readline(), 6)
        if not line:
            assert owner.stderr is not None
            pytest.fail((await owner.stderr.read()).decode("utf-8", errors="replace"))
        witness = cast("dict[str, object]", json.loads(line))
        assert not stop_forward_absent(witness)

        class LostReply(_FakeTransport):
            def stop_forward_witness(self, sid: str) -> dict[str, object]:
                return witness

            async def stop_exact_host(
                self, reg: HostRegistration, *, before_dispatch: Callable[[], Awaitable[None]],
            ) -> bool:
                await before_dispatch()
                await self.stop_host(reg)
                raise OSError("fixture: lost reply")

            async def confirm_end_absence(self, sid: str, original: HostRegistration) -> bool:
                return sid == original.session_id and not self.registrations.get(sid)

        transport = LostReply()
        before, db = reopen_facade(transport)
        try:
            session = await before.start_session(session_id="crashed-owner", cwd=str(tmp_path))
            sid = session.session_id
            assert db.reserve_worktree_ownership("retained", sid, now=time.time())
            with pytest.raises(TransportUnavailableError, match="lost reply"):
                await before.end_session(sid)
        finally:
            await before.shutdown_core_v2()
            db.close()

        after, db = reopen_facade(transport)
        try:
            after.mark_startup_reattach_pending()
            with pytest.raises(TransportUnavailableError, match="stop-forward-cleanup-pending"):
                await after.end_session(sid)
            assert db.exact_end_worktree_held(sid)
            assert db.get_worktree_ownership("retained") is not None and transport.stop_calls == 1

            owner.kill()
            await asyncio.wait_for(owner.wait(), 2)
            limit = asyncio.get_running_loop().time() + 8
            while not stop_forward_absent(witness):
                if asyncio.get_running_loop().time() >= limit:
                    pytest.fail("control forward survived owner loss")
                await asyncio.sleep(.025)
            assert (await after.end_session(sid)).status.value == "ended"
            assert db.get_worktree_ownership("retained") is None and transport.stop_calls == 1
        finally:
            await after.shutdown_core_v2()
            db.close()
    finally:
        if owner is not None and owner.returncode is None:
            owner.kill()
            await owner.wait()
        sockets.cleanup()
