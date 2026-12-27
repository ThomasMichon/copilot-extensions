"""The dedicated local legacy Host owns an escaped child after its leader exits."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from agent_remote_driver.session_host import host_shutdown
from agent_remote_driver.session_host.client import SessionHostClient
from agent_remote_driver.session_host.host_custody import drain_local_child_tree
from agent_remote_driver.session_host.launcher import launch_session_host
from agent_remote_driver.session_host.osutil import process_start_time

from test_session_host import hosted_workspace as hosted_workspace

_CHILD = """
import json, subprocess, sys
from pathlib import Path

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(12)"],
    start_new_session=True,
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
Path(sys.argv[1]).write_text(json.dumps(child.pid), encoding="utf-8")
sys.stdin.readline()
"""


async def _wait_until_gone(pid: int, start: str) -> None:
    async def poll() -> None:
        while process_start_time(pid) == start:
            await asyncio.sleep(0.025)

    await asyncio.wait_for(poll(), timeout=5)


@pytest.mark.asyncio
async def test_local_legacy_drain_reports_an_unconfirmed_descendant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ExitedChild:
        pid = 42
        returncode = 0

        async def wait(self) -> int:
            return 0

    drain = AsyncMock(return_value=1)
    monkeypatch.setattr(host_shutdown, "drain", drain)
    with pytest.raises(RuntimeError, match="descendant drain is incomplete"):
        await drain_local_child_tree(ExitedChild())
    assert drain.call_args.kwargs["require_pin"] is True


@pytest.mark.asyncio
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux child subreaper")
@pytest.mark.parametrize("stop", ["wire", "owner"])
async def test_local_legacy_host_drains_escaped_descendant_after_leader_exits(
    tmp_path: Path, hosted_workspace: Path, stop: str,
) -> None:
    started = tmp_path / "descendant.json"
    handle = await asyncio.to_thread(
        launch_session_host, [sys.executable, "-c", _CHILD, str(started)],
        state_dir=tmp_path, cwd=str(hosted_workspace), lifetime_policy="legacy",
    )
    try:
        client = await SessionHostClient.connect(port=handle.port)
        try:
            await client.attach(0, nonce=handle.nonce.encode())
            leader_start = process_start_time(handle.child_pid)
            assert leader_start is not None

            async def read_pid() -> int:
                while True:
                    try:
                        return int(json.loads(started.read_text(encoding="utf-8")))
                    except (FileNotFoundError, json.JSONDecodeError):
                        await asyncio.sleep(0.025)

            descendant = await asyncio.wait_for(read_pid(), timeout=5)
            descendant_start = process_start_time(descendant)
            assert descendant_start is not None
            await client.write(b"exit\n")
            await _wait_until_gone(handle.child_pid, leader_start)
            assert process_start_time(descendant) == descendant_start
            if stop == "owner":
                handle.proc.terminate()
                assert await asyncio.to_thread(handle.proc.wait, 8) == 0
            else:
                await client.terminate()
            await _wait_until_gone(descendant, descendant_start)
        finally:
            await client.close()
    finally:
        if handle.proc.poll() is None:
            handle.proc.terminate()
            await asyncio.to_thread(handle.proc.wait, 8)
