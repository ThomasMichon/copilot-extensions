"""The original local launcher owns an ACP Host until durable registration."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent_bridge import hosted_cleanup_pending
from agent_bridge.hosted_transport_launch import HostedLaunchCustody
from agent_bridge.session_host.host_record import HostRecord
from agent_bridge.session_host.local_spawner import LocalSpawner
from agent_remote_driver.session_host.launcher import HostHandle, launch_session_host
from agent_remote_driver.session_host.startup_admission import StartupHandoff


@pytest.mark.asyncio
async def test_only_the_original_indexed_host_commits_the_startup_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned = SimpleNamespace(nonce="fixture-launch", host_pid=10, child_pid=11)
    spawn = AsyncMock(return_value=spawned)
    monkeypatch.setattr(LocalSpawner, "spawn", spawn)
    custody = HostedLaunchCustody()
    await custody.spawn(["fixture-command"])
    invocation = spawn.await_args
    assert invocation is not None
    handoff = invocation.kwargs["startup_handoff"]
    try:
        assert handoff.reader is not None
        with pytest.raises(RuntimeError, match="durably indexed"):
            custody.confirm_registration(HostRecord("fixture", 1, 10, 11, nonce="replacement"))
        assert handoff.reader is not None
        custody.confirm_registration(HostRecord("fixture", 1, 10, 11, nonce=spawned.nonce))
        assert handoff.reader is None
    finally:
        handoff.close()


@pytest.mark.skipif(sys.platform != "linux", reason="native POSIX process custody")
@pytest.mark.parametrize("committed", [False, True], ids=["bridge lost", "durably indexed"])
def test_real_host_ends_only_if_original_launcher_is_lost_before_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool,
) -> None:
    workspace = tmp_path / "workspace"
    (workspace / ".git").mkdir(parents=True)
    config = workspace / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("expose_agent: true\n", encoding="utf-8")
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    release = tmp_path / "child-release"
    child = (
        "import sys,time; from pathlib import Path\n"
        "while not Path(sys.argv[1]).exists(): time.sleep(.02)\n"
    )
    handoff = StartupHandoff()
    handle: HostHandle | None = None
    try:
        handle = launch_session_host(
            [sys.executable, "-c", child, str(release)], cwd=str(workspace),
            state_dir=tmp_path / "hosts", ready_timeout=15, startup_handoff=handoff,
        )
        assert handle.host_start and handle.child_start
        if committed:
            handoff.commit()
            with pytest.raises(subprocess.TimeoutExpired):
                handle.proc.wait(timeout=0.3)
            release.touch()
        else:
            handoff.close()
        assert handle.proc.wait(timeout=10) == 0
        assert hosted_cleanup_pending.exited(handle.child_pid, handle.child_start)
    finally:
        handoff.close()
        if handle is not None and handle.proc.poll() is None:
            release.touch()
            try:
                handle.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                handle.proc.kill()
                handle.proc.wait(timeout=10)
