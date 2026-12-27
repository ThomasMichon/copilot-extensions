"""The dedicated local legacy Host owns an escaped child after its leader exits."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

from agent_procutil import no_window_kwargs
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

_PAUSED_HOST = """
import asyncio, sys
from pathlib import Path
from agent_remote_driver.session_host import host, host_custody, host_shutdown, launcher

launcher._ACP_STDIO_LIMIT_BYTES = 256
host_custody._CHILD_PIPE_GRACE_S = .15
host_shutdown.SHUTDOWN_DEADLINE_S = 3.0
marker = Path(sys.argv[1])

async def pause_reader(self):
    while not self._child.stdout._paused:
        await asyncio.sleep(.01)
    marker.write_text(str(self._child.pid), encoding="utf-8")
    await asyncio.Future()

host.SessionHost._forward_child = pause_reader
sys.exit(launcher.main(sys.argv[2:]))
"""
_PAUSED_CHILD = _CHILD.replace(
    "sys.stdin.readline()",
    "sys.stdout.buffer.write(b'x' * 65536)\nsys.stdout.flush()\nsys.stdin.readline()",
)


async def _wait_until_gone(pid: int, start: str) -> None:
    async def poll() -> None:
        while process_start_time(pid) == start:
            await asyncio.sleep(0.025)

    await asyncio.wait_for(poll(), timeout=5)


@pytest.mark.asyncio
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux child subreaper")
async def test_local_owner_stop_drains_an_escaped_descendant_with_stdout_paused(
    tmp_path: Path, hosted_workspace: Path,
) -> None:
    marker, started = tmp_path / "paused", tmp_path / "descendant.json"
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _PAUSED_HOST, str(marker),
        "--state-file", str(tmp_path / "host.json"), "--cwd", str(hosted_workspace),
        "--local-birth-evidence", "--lifetime-policy", "legacy",
        "--", sys.executable, "-c", _PAUSED_CHILD, str(started),
        **no_window_kwargs(),
    )
    try:
        for _ in range(200):
            if marker.exists():
                break
            assert proc.returncode is None
            await asyncio.sleep(.025)
        leader = int(marker.read_text(encoding="utf-8"))
        descendant = int(started.read_text(encoding="utf-8"))
        leader_start, descendant_start = process_start_time(leader), process_start_time(descendant)
        assert leader_start is not None and descendant_start is not None
        proc.terminate()
        assert await asyncio.wait_for(proc.wait(), 5) == 0
        await _wait_until_gone(leader, leader_start)
        await _wait_until_gone(descendant, descendant_start)
    finally:
        if proc.returncode is None:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), 5)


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
