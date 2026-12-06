"""A hosted launch whose processes outlive cleanup blocks every relaunch.

Until the processes a failed or stopped hosted launch left behind are seen to
exit, no resume round, recreate or resync of that session may start a second
agent beside them; once they have exited, a relaunch proceeds.
"""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import sys
import time
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agent_bridge import hosted_cleanup_pending
from agent_bridge.db import Database
from agent_bridge.hosted_cleanup_pending import HostedCleanupPendingError
from agent_bridge.session_host.spawner import SpawnedHost
from agent_bridge.session_manager import SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


def _sleeper() -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


def _stop(proc: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(5)


@pytest.fixture
def survivors(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[subprocess.Popen[bytes]]]:
    """Every hosted child runs as another user: its reap cannot signal it.

    The reap stops the Host; the child is left running, as a sudo-wrapped
    elevated child is until its stdin closes.
    """
    procs: list[subprocess.Popen[bytes]] = []

    def terminate(
        child_pid: int | None, _child_start: str | None,
        host_pid: int | None, _host_start: str | None,
    ) -> tuple[list[int], list[int], list[int]]:
        for proc in procs:
            if proc.pid == host_pid:
                _stop(proc)
        return ([host_pid] if host_pid else []), ([child_pid] if child_pid else []), []

    monkeypatch.setattr("agent_bridge.hosted_transport_launch.terminate_hosted_tree", terminate)
    monkeypatch.setattr("agent_bridge.hosted_transport_launch.ELEVATED_EXIT_GRACE_S", 0.3)
    monkeypatch.setattr("agent_bridge.hosted_transport_launch._REAP_GRACE_S", 0.3)
    monkeypatch.setattr("agent_bridge.bridge_lock.remove_sync", lambda *_: None)
    yield procs
    for proc in procs:
        _stop(proc)


def _events(session: Any, event_type: str) -> list[Any]:
    return [e for e in session.event_log.get_events() if e.event == event_type]


@pytest.mark.asyncio
async def test_surviving_child_blocks_every_relaunch_until_it_exits(
    tmp_db: Database, spawn_target: SpawnTarget, mock_acp_client: MagicMock,
    hosted_acp_open: Any, survivors: list[subprocess.Popen[bytes]],
) -> None:
    mode = {"spawn": False, "fail": False}
    launches: list[int] = []

    async def connect(target: SpawnTarget, **kwargs: Any) -> tuple[Any, str]:
        spawner = kwargs.get("spawner")
        if mode["spawn"] and spawner is not None:
            child, host = _sleeper(), _sleeper()
            survivors.extend([child, host])
            spawner._retain(SpawnedHost(
                local_port=0, host_pid=host.pid, child_pid=child.pid, protocol_version=1,
            ))
            launches.append(child.pid)
            if mode["fail"]:
                raise asyncio.TimeoutError()
        opened: tuple[Any, str] = await hosted_acp_open(mock_acp_client, kwargs)
        return opened

    with patch("agent_bridge.session_manager.AcpClient", return_value=mock_acp_client):
        sm = SessionManager(tmp_db)
        cast(Any, sm)._connect_via_session_host = connect
        session = await sm.start_session(spawn_target, agent_name="a")
        sid = session.session_id
        session.status = SessionStatus.STOPPED
        tmp_db.update_session_status(sid, SessionStatus.STOPPED.value, 0.0)
        cast(Any, sm)._try_reattach_live_host = AsyncMock(return_value=False)
        mode.update(spawn=True, fail=True)

        # The failed round's child survives its reap: no further round runs.
        with pytest.raises(HostedCleanupPendingError) as refused:
            await sm.resume_session(sid, drain=False, allow_recreate=True)
        assert len(launches) == 1
        survivor = launches[0]
        assert str(survivor) not in str(refused.value)
        assert session.status is SessionStatus.STOPPED
        assert _events(session, "acp_resume_retry") == []
        assert _events(session, "acp_resume_recreated") == []
        pending = _events(session, "remote_launch_cleanup_pending")
        assert [e.data["message"] for e in pending] == [str(HostedCleanupPendingError())]

        # Neither a later resume, a recreate nor a resync launches beside it.
        mode["fail"] = False
        with pytest.raises(HostedCleanupPendingError):
            await sm.resume_session(sid, drain=False, allow_recreate=True)
        with pytest.raises(HostedCleanupPendingError):
            await sm.resync_session(sid)
        assert launches == [survivor]

        # Once it has exited, the relaunch proceeds.
        for proc in survivors:
            if proc.pid == survivor:
                _stop(proc)
        resumed = await sm.resume_session(sid, drain=False)
        assert resumed.status is SessionStatus.IDLE
        assert len(launches) == 2


@pytest.mark.asyncio
async def test_replaced_local_host_that_survives_refuses_the_relaunch(
    tmp_db: Database, survivors: list[subprocess.Popen[bytes]],
) -> None:
    from zdd.diagnostics import process_start_time

    child, host = _sleeper(), _sleeper()
    survivors.extend([child, host])
    rec = SimpleNamespace(
        session_id="sid-resync", boundary="local", host_pid=host.pid, child_pid=child.pid,
        extra={
            "hosted_transport": "ssh", "child_process_start": process_start_time(child.pid),
            "host_process_start": process_start_time(host.pid),
        },
    )
    sm = SessionManager(tmp_db)

    with pytest.raises(HostedCleanupPendingError):
        await sm._retire_replaced_host(rec, "resync replaces the agent")
    with pytest.raises(HostedCleanupPendingError):
        hosted_cleanup_pending.require_settled("sid-resync")
    hosted_cleanup_pending.require_settled("another-session")

    _stop(child)
    hosted_cleanup_pending.require_settled("sid-resync")


def test_pending_entry_settles_when_its_pid_is_reused() -> None:
    proc = _sleeper()
    try:
        # A pid that no longer carries its launch identity is not a survivor.
        assert not hosted_cleanup_pending.record("sid-reuse", [proc.pid], {proc.pid: "1"})
        hosted_cleanup_pending._write(hosted_cleanup_pending._path("sid-reuse"), {
            "session_id": "sid-reuse", "elevated": False,
            "processes": [{"pid": proc.pid, "start": "1"}],
        })
        assert hosted_cleanup_pending.settled("sid-reuse", 0)
        assert not hosted_cleanup_pending._path("sid-reuse").exists()

        assert hosted_cleanup_pending.record("sid-live", [proc.pid], {})
        start = time.monotonic()
        assert not hosted_cleanup_pending.settled("sid-live", 0.1)
        assert time.monotonic() - start >= 0.1
    finally:
        _stop(proc)
    assert hosted_cleanup_pending.settled("sid-live", 2)


def test_unreadable_entry_never_settles() -> None:
    path = hosted_cleanup_pending._path("sid-corrupt")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    with pytest.raises(HostedCleanupPendingError):
        hosted_cleanup_pending.require_settled("sid-corrupt")
    assert hosted_cleanup_pending.record("sid-corrupt", [], {})
