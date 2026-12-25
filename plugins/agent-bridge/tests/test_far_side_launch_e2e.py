"""The bridge's v2 launch against the real far-side bundle, through a local exec.

No ssh: the transport runs each far-side command in a local ``bash`` and
the forward is the identity, so the bridge reaches the Host's own port. The
launch must journal its intent before the launch runs, prove the Host by
the handshake, keep the secret out of every argv, environment and log, and
leave a Host that the v2 terminate drains completely.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("filesystem"),
    pytest.mark.effect("process"),
    pytest.mark.effect("network"),
    pytest.mark.contract("agent_bridge.session_host.far_side_launch"),
]

if sys.platform != "linux":
    pytest.skip("the v2 far side is Linux-only", allow_module_level=True)

from agent_remote_driver.session_host import host_registration as reg
from test_session_host_launch_v2 import (
    _ECHO,
    _POLICY_CONTEXT,
    _env,
    _kill_host,
    _running,
    _session,
    _stat_fields,
    _wait_gone,
    _workspace,
)

from agent_bridge.session_host import far_side_client, far_side_v2, host_record_v2
from agent_bridge.session_host.far_side_launch import launch_v2
from agent_bridge.session_host.host_index import HostIndex, HostRecord

_SID = "sid-1"
_VENUE = {"kind": "container", "id": "abc", "pid_mode": ""}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "home"
    path.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(path))
    return path


@pytest.fixture(scope="module")
def bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    from agent_remote_driver.session_host.bundle import build_session_host_bundle

    path, _sha = build_session_host_bundle(dest_dir=str(tmp_path_factory.mktemp("bundles")))
    return Path(path)


class _LocalExec:
    """The far side as a local ``bash``; ``run`` holds its process until it is reaped."""

    boundary = "container"

    def __init__(self, home: Path, bindir: Path, index_path: Path) -> None:
        self.home = home
        self.bindir = bindir
        self.index_path = index_path
        self.commands: list[str] = []
        self.at_launch: dict[str, HostRecord] | None = None
        self.ready: dict[str, Any] | None = None

    async def run(
        self, command: str, *, timeout: float = 60.0, input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        self.commands.append(command)
        if "--launch-v2" in command:
            # What a bridge that died here would find on restart.
            self.at_launch = await asyncio.to_thread(HostIndex(self.index_path).v2_launches)
        env = _env(self.home)
        env["PATH"] = f"{self.bindir}{os.pathsep}{env.get('PATH', '')}"
        process = await asyncio.create_subprocess_exec(
            "bash", "-c", command, env=env, start_new_session=True,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(process.communicate(input_bytes), timeout)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        text = out.decode()
        for line in text.splitlines():
            if line.startswith(far_side_v2.READY_PREFIX):
                # Kept for cleanup even when the bridge rejects the launch.
                self.ready = json.loads(line[len(far_side_v2.READY_PREFIX):])
        return process.returncode or 0, text, err.decode()


class _Loopback:
    """The identity forward: the Host's own port is already local."""

    def __init__(self, config: Any, remote_port: int) -> None:
        self.remote_port = remote_port
        self.cancels = 0

    async def establish(self) -> int:
        return self.remote_port

    async def cancel(self) -> None:
        self.cancels += 1


async def _venue() -> dict[str, Any]:
    return dict(_VENUE)


@pytest.mark.asyncio
async def test_a_real_far_side_launch_is_journalled_proven_and_drained(
    bundle: Path, home: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "python3").symlink_to(sys.executable)
    index_path = tmp_path / "bridge" / "hosts" / "index.json"
    index = HostIndex(index_path)
    far = _LocalExec(home, bindir, index_path)
    workspace = _workspace(tmp_path)
    forwards: list[_Loopback] = []

    def forward(config: Any, remote_port: int) -> _Loopback:
        forwards.append(_Loopback(config, remote_port))
        return forwards[-1]

    try:
        launched = await launch_v2(
            far, index, bundle=str(bundle), session_id=_SID,
            child_argv=[sys.executable, "-c", _ECHO], boundary="container", config=object(),
            endpoint_for=lambda remote, local: {
                "kind": "container", "remote_port": remote, "local_port": local,
                "reverse_forwards": [], "ssh": {"host_alias": "venue.example"},
            },
            runtime_identity=_venue, cwd=str(workspace), policy_context=_POLICY_CONTEXT,
            forward_factory=forward,
        )
        record = launched.record
        assert far.ready is not None and far.ready["host_pid"] == record.host_pid

        # Intent before effect: the launch ran only once its record was on disk.
        assert far.at_launch is not None and list(far.at_launch) == [_SID]
        intent = far.at_launch[_SID]
        assert intent.launch_state == host_record_v2.LAUNCHING
        assert intent.launch_id == record.launch_id and intent.port == 0

        # Proven live, durably, with the identity the handshake verified.
        assert record.launch_state == host_record_v2.LIVE
        assert record.host_sid == record.host_pid == os.getsid(record.host_pid)
        fields = _stat_fields(record.host_pid)
        assert fields is not None and fields[19] == str(record.host_start_ticks)
        assert record.child_pid == launched.snapshot["child_pid"] > 0
        assert record.p3_eligible and record.runtime_identity == _VENUE
        assert launched.local_port == record.port == forwards[0].remote_port
        assert forwards[0].cancels == 0
        reloaded = await asyncio.to_thread(HostIndex(index_path).v2_launches)
        assert reloaded[_SID].launch_state == host_record_v2.LIVE
        assert reloaded[_SID].host_generation == record.host_generation
        names = set(os.listdir(_session(home, _SID)))
        assert {f"{record.launch_id}.claim", f"{record.launch_id}.json"} <= names

        # The secret is on stdin only: never in argv, an environment or a log.
        secret = record.launch_secret.encode()
        assert all(record.launch_secret not in command for command in far.commands)
        for pid in (record.host_pid, record.child_pid):
            assert secret not in Path(f"/proc/{pid}/cmdline").read_bytes()
            assert secret not in Path(f"/proc/{pid}/environ").read_bytes()
        assert record.launch_secret not in caplog.text
        assert record.launch_secret not in repr(record)

        auth = far_side_v2.make_auth(record.launch_secret, _SID, record.launch_id)
        expected = far_side_v2.expected_identity(
            port=record.port, host_pid=record.host_pid,
            host_start_ticks=record.host_start_ticks,
            boot_id=str(record.instance["boot_id"]),
        )
        assert await far_side_client.terminate(
            "127.0.0.1", launched.local_port, auth, expected,
        ) == ("complete", 0)
        assert _wait_gone(record.host_pid)
        assert not _running(record.child_pid)
        assert set(os.listdir(_session(home, _SID))) == {reg.DIR_TOKEN, reg.HOST_LOCK}
    finally:
        _kill_host(far.ready)
