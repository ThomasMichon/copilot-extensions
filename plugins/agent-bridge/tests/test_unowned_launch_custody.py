"""A Session Host launch no owner holds but its caller is never left running unindexed.

A local start, resume or relaunch spawns its Host without a launch owner:
until the launch is indexed, the connector is its only holder. A local spawn
starts the Host in a worker thread a cancellation cannot stop, so a cancelled
caller is held until the spawn ends and the Host it started is then reaped. A
failure or cancellation while the connection is set up (connect, attach,
streams) reaps the Host like a failed start before it is raised (as the
launch stage's :class:`~agent_bridge.connect.ConnectError`).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agent_remote_driver.session_host.client import SessionHostClient

from agent_bridge.connect import ConnectError, ConnectTracker
from agent_bridge.db import Database
from agent_bridge.session_host.spawner import RemoteSpawnCleanupPendingError
from agent_bridge.session_manager import SessionManager
from agent_bridge.transport import SpawnTarget

_SID = "new"


class _Harness:
    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, boundary: str = "local",
    ) -> None:
        self.db = Database(tmp_path / "sessions.db")
        self.manager = SessionManager(self.db, session_host_state_dir=str(tmp_path / "hosts"))
        remote = boundary != "local"
        self.spawned = SimpleNamespace(
            nonce="launch", local_port=1, host_pid=10, child_pid=11, boundary=boundary,
            forward=object() if remote else None, relay=[object()] if remote else None,
            aclose=AsyncMock(),
        )
        self.spawner = SimpleNamespace(
            boundary=boundary, spawn=AsyncMock(return_value=self.spawned),
            abort_spawned=AsyncMock(return_value=True),
        )
        self.sock = SimpleNamespace(
            attach=AsyncMock(return_value=SimpleNamespace(preference_receipt=None)),
            terminate=AsyncMock(), close=AsyncMock(),
        )
        self.streams = SimpleNamespace(
            aclose=AsyncMock(), reader=object(), writer=object(),
            on_transport_lost=None, on_child_exit=None,
        )
        self.connect = AsyncMock(return_value=self.sock)
        self.open_streams = AsyncMock(return_value=self.streams)
        self.reap = AsyncMock(return_value=(True, False))
        self.pinned = True
        self.result: dict[str, Any] = {}
        monkeypatch.setattr(SessionHostClient, "connect", self.connect)
        monkeypatch.setattr(
            "agent_bridge.session_host.acp_adapter.open_acp_streams", self.open_streams,
        )
        monkeypatch.setattr("agent_bridge.session_manager.AcpClient", MagicMock())
        monkeypatch.setattr(
            "agent_bridge.session_host_launch_custody._pinned", lambda _spawned: self.pinned,
        )
        monkeypatch.setattr(
            "agent_bridge.session_host_launch_custody._reap_unindexed_local_launch", self.reap,
        )

    async def connect_session(self) -> Any:
        return await self.manager._connect_via_session_host(
            SpawnTarget(type="command", cwd="/workspace"),
            tracker=ConnectTracker(lambda *_a: None, session_id=_SID), session_id=_SID,
            on_acp_event=lambda *_a: None, permission_callback=None, spawner=self.spawner,
            remote_child_argv=["agent", "--acp"], remote_cwd="/workspace",
            parity_fault_result=self.result,
        )

    def gate(self, attribute: Any, value: Any) -> tuple[asyncio.Event, asyncio.Event]:
        """Make ``attribute`` (an AsyncMock) wait for a gate before ``value``."""
        began, opened = asyncio.Event(), asyncio.Event()

        async def gated(*_a: Any, **_kw: Any) -> Any:
            began.set()
            await opened.wait()
            if isinstance(value, BaseException):
                raise value
            return value

        attribute.side_effect = gated
        return began, opened


@pytest.fixture
def harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, permitted_provider_hosting: Any,
) -> Any:
    world = _Harness(monkeypatch, tmp_path)
    yield world
    world.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["connect", "attach", "streams"])
async def test_a_failed_connection_setup_reaps_the_unindexed_local_host(
    harness: _Harness, stage: str,
) -> None:
    """4851579143: a setup failure no longer strands the Host it spawned."""
    failing = {
        "connect": harness.connect, "attach": harness.sock.attach,
        "streams": harness.open_streams,
    }[stage]
    failing.side_effect = OSError(f"{stage} failed")

    with pytest.raises(ConnectError) as raised:
        await harness.connect_session()

    assert isinstance(raised.value.__cause__, OSError)

    harness.reap.assert_awaited_once_with(harness.spawned)
    harness.spawned.aclose.assert_awaited_once()
    connected = stage != "connect"
    assert harness.sock.terminate.await_count == int(connected)
    assert harness.sock.close.await_count == int(connected)
    harness.streams.aclose.assert_not_awaited()
    assert harness.result["host_process_removed"] is True
    assert harness.manager._host_index.get(_SID) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["kill unconfirmed", "unpinned"])
async def test_an_inconclusive_setup_rollback_retains_target_ownership(
    harness: _Harness, why: str,
) -> None:
    """A Host neither its pins nor a TERMINATE could reach is not reported gone."""
    harness.connect.side_effect = OSError("connect failed")
    if why == "unpinned":
        harness.pinned = False
    else:
        harness.reap.return_value = (False, False)

    with pytest.raises(ConnectError) as raised:
        await harness.connect_session()

    pending = raised.value.__cause__
    assert isinstance(pending, RemoteSpawnCleanupPendingError)
    assert isinstance(pending.__cause__, OSError)
    assert harness.result["host_process_removed"] is False


@pytest.mark.asyncio
async def test_a_cancelled_local_spawn_is_held_until_its_host_can_be_reaped(
    harness: _Harness,
) -> None:
    began, opened = harness.gate(harness.spawner.spawn, harness.spawned)
    task = asyncio.create_task(harness.connect_session())
    await began.wait()
    task.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done()  # The spawn's Host is not dropped with the caller.

    opened.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    harness.reap.assert_awaited_once_with(harness.spawned)
    harness.spawned.aclose.assert_awaited_once()
    harness.connect.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_spawn_failing_under_a_cancelled_caller_has_nothing_to_reap(
    harness: _Harness,
) -> None:
    began, opened = harness.gate(harness.spawner.spawn, OSError("spawn failed"))
    task = asyncio.create_task(harness.connect_session())
    await began.wait()
    task.cancel()
    await asyncio.sleep(0)
    opened.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    harness.reap.assert_not_awaited()
    harness.connect.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_cancelled_connect_reaps_the_unindexed_local_host(harness: _Harness) -> None:
    began, opened = harness.gate(harness.connect, harness.sock)
    task = asyncio.create_task(harness.connect_session())
    await began.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    harness.reap.assert_awaited_once_with(harness.spawned)
    harness.spawned.aclose.assert_awaited_once()
    assert harness.manager._host_index.get(_SID) is None


@pytest.mark.asyncio
async def test_a_failed_remote_connection_setup_stops_the_far_side_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, permitted_provider_hosting: Any,
) -> None:
    harness = _Harness(monkeypatch, tmp_path, boundary="codespace")
    try:
        harness.connect.side_effect = OSError("connect failed")

        with pytest.raises(ConnectError) as raised:
            await harness.connect_session()

        assert isinstance(raised.value.__cause__, OSError)

        harness.spawner.abort_spawned.assert_awaited_once_with(harness.spawned, _SID)
        harness.reap.assert_not_awaited()
        harness.spawned.aclose.assert_awaited_once()
        assert _SID not in harness.manager._forwards and _SID not in harness.manager._relays
        assert harness.result["remote_authority_removed"] is True
    finally:
        harness.db.close()
