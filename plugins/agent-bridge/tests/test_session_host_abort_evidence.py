"""A failed launch keeps its far-side evidence; the bridge settles it by verdict.

The launch-cleanup stop asks the launch's own Host to exit and never writes,
renames or removes the authority file. A reply the bridge rejects (here, a
verdict followed by a blank line) is not a confirmed stop, so the launch stays
owned; a later recovery still reads the launch's identity from the file it left
and settles the launch only on a verdict it accepts. The far side runs for
real against the stand-in Session Host from ``test_hosted_remote_stop``.
"""

from __future__ import annotations

import ast
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
from agent_procutil import no_window_flags
from test_hosted_remote_stop import NONCE, _Host, linux_only

from agent_bridge.session_host import spawner as sp
from agent_bridge.session_host.remote_stop import STOP_MARKER


class _LocalFarSide:
    """Runs far-side commands on this machine as a container transport would.

    ``blank_after`` names the stop requests (0-based) whose verdict is
    followed by a blank line, which the bridge must reject as unusable.
    """

    boundary = "container"

    def __init__(self, *, blank_after: frozenset[int] = frozenset()) -> None:
        self.blank_after = blank_after
        self.stops: list[dict[str, object]] = []
        self.reads = 0

    async def run(
        self, command: str, *, timeout: float = 60.0, raw_stdout: bool = False,
    ) -> tuple[int, str, str]:
        if command.startswith("python3 -I -S -c "):
            # Far-side Python (a stop or an authority read) runs under this
            # interpreter, as the far side's python3 would run it.
            words = shlex.split(command)
            assert words[:4] == ["python3", "-I", "-S", "-c"]
            tail = ""
            if STOP_MARKER in command:
                header = words[4].split("\n", 1)[0].removeprefix("ARGS = ")
                tail = "\n\n" if len(self.stops) in self.blank_after else ""
                self.stops.append(json.loads(ast.literal_eval(header)))
            else:
                self.reads += 1
            result = subprocess.run(
                [sys.executable, "-I", "-S", "-c", words[4]],
                capture_output=True, text=True, timeout=90, creationflags=no_window_flags(),
            )
            out = result.stdout + tail
            return result.returncode, out if raw_stdout else out.rstrip(), result.stderr
        result = subprocess.run(
            ["bash", "-c", command], capture_output=True, text=True, timeout=30,
            creationflags=no_window_flags(),
        )
        return result.returncode, result.stdout.rstrip(), result.stderr


def _spawner(transport: object, root: Path) -> sp.CodeSpaceSpawner:
    return sp.CodeSpaceSpawner(cast(sp.RemoteTransport, transport), remote_dir=str(root))


@linux_only
@pytest.mark.asyncio
async def test_a_rejected_stop_reply_keeps_ownership_until_recovery_verifies(
    tmp_path: Path,
) -> None:
    hosts = tmp_path / "hosts"
    hosts.mkdir()
    launch = _Host(hosts)
    try:
        # A real Host also records its own PID as ``pid``, which recovery reads.
        launch.write(pid=launch.pids[0])
        recorded = launch.state.read_bytes()
        transport = _LocalFarSide(blank_after=frozenset({0, 1}))
        spawner = _spawner(transport, tmp_path)

        with pytest.raises(sp.RemoteSpawnCleanupPendingError):
            await spawner._require_remote_cleanup(
                str(launch.state), "s1", NONCE, RuntimeError("post-launch setup failed"),
            )

        # The far side did stop the Host, but its reply was rejected: the
        # launch's evidence survives unchanged.
        assert launch.process.wait(timeout=10) == 0
        assert len(transport.stops) == 1
        assert launch.state.read_bytes() == recorded

        with pytest.raises(ConnectionError, match="could not verify death"):
            await spawner.recover_record("s1")

        transport.blank_after = frozenset()
        with pytest.raises(sp.RemoteHostDeadError):
            await spawner.recover_record("s1")
        assert len(transport.stops) == 3
        # No stop or recovery changes the authority file.
        assert launch.state.read_bytes() == recorded
    finally:
        launch.close()


@linux_only
@pytest.mark.asyncio
async def test_an_accepted_stop_confirms_cleanup_in_one_request(tmp_path: Path) -> None:
    launch = _Host(tmp_path)
    try:
        recorded = launch.state.read_bytes()
        transport = _LocalFarSide()

        assert await _spawner(transport, tmp_path)._abort_remote_launch(
            str(launch.state), "s1", expected_nonce=NONCE,
        )

        assert len(transport.stops) == 1
        assert "retire" not in transport.stops[0]
        assert launch.process.wait(timeout=10) == 0
        # The authority is left as the Host wrote it; the next launch's
        # preparation clears it under the target lock.
        assert launch.state.read_bytes() == recorded
    finally:
        launch.close()


@linux_only
@pytest.mark.asyncio
async def test_a_rejected_stop_reply_does_not_confirm_cleanup(tmp_path: Path) -> None:
    launch = _Host(tmp_path)
    try:
        transport = _LocalFarSide(blank_after=frozenset({0}))

        assert not await _spawner(transport, tmp_path)._abort_remote_launch(
            str(launch.state), "s1", expected_nonce=NONCE,
        )

        assert len(transport.stops) == 1
    finally:
        launch.close()


class _BoundarylessTransport:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def run(self, command: str, **_kwargs: object) -> tuple[int, str, str]:
        self.calls.append("run")
        return 0, "", ""

    async def push_file(self, *_args: object, **_kwargs: object) -> None:
        self.calls.append("push_file")

    async def path_exists(self, *_args: object, **_kwargs: object) -> bool:
        self.calls.append("path_exists")
        return False


@pytest.mark.asyncio
async def test_a_transport_without_a_boundary_is_refused_before_any_call(tmp_path: Path) -> None:
    transport = _BoundarylessTransport()
    spawner = _spawner(transport, tmp_path)

    with pytest.raises(sp.RemoteLaunchUnsupportedError):
        await spawner.spawn(["copilot"], session_id="s")

    assert spawner.boundary == ""
    assert transport.calls == []
