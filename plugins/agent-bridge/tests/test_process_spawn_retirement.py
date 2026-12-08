"""A bridge-owned relaunch never runs beside a still-indexed Session Host.

A resync's client shutdown only detaches from a hosted launch, and a failed
reattach leaves a live Host indexed. Before resync, the resume ladder or the
recreate fallback spawns a bridge-owned child (``core.spawn``), the indexed
launch is stopped through its Host and retired; an exit that is not confirmed
keeps the ``retiring`` record and nothing is spawned.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from test_hosted_local_reap import _CHILD, _HOST, _reconnect, _stored, _World
from test_hosted_local_reap import world as world

from agent_bridge.session_host_launch_fence import LaunchFencePendingError, is_retiring
from agent_bridge.session_status import SessionStatus
from agent_bridge.spawn_target import SpawnTarget

_ACP = "native-1"


def _hosted_command(session_manager: Any, *, status: SessionStatus) -> Any:
    from agent_bridge.session_host.host_index import HostRecord
    from agent_bridge.session_manager import Session

    target = SpawnTarget(type="command", spawn_command=["provider", "--acp"], cwd="/w")
    session = Session("s1", "one", target)
    session.acp_session_id = _ACP
    session.status = status
    session_manager._sessions["s1"] = session
    session_manager._db.create_session(
        "s1", "one", None, "/w", "command", status.value, time.time(),
    )
    session_manager._host_index.register(HostRecord(
        session_id="s1", port=5555, host_pid=_HOST, child_pid=_CHILD, nonce="launch-1",
        boundary="local", created_at=100.0, endpoint={},
        extra={
            "host_process_start": "tok-host", "child_process_start": "tok-child",
            "hosted_transport": "command",
        },
    ))
    return session


class _Spawns:
    """Records what was still indexed and signalled when ``core.spawn`` ran."""

    def __init__(self, session_manager: Any, world: _World) -> None:
        self.calls: list[tuple[Any, list[tuple[int, str]]]] = []
        self._manager, self._world = session_manager, world

    async def __call__(self, target: SpawnTarget) -> Any:
        self.calls.append((_stored(self._manager), list(self._world.signals)))
        proc = MagicMock()
        proc.proc.pid = 4242
        proc.proc.returncode = None
        return proc


def _client() -> MagicMock:
    client = MagicMock(is_running=True, pid=4242, acp_session_id=_ACP)
    client.start = AsyncMock()
    client.load_session = AsyncMock()
    client.shutdown = AsyncMock()
    client.start_streams = AsyncMock()
    client.stderr_tail = MagicMock(return_value="")
    return client


def _host_answers_liveness(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The Host and child are running until the Host stops its tree."""
    monkeypatch.setattr(
        "agent_remote_driver.session_host.osutil.pid_alive", lambda pid: pid not in world.gone,
    )


def _record_reattach(session_manager: Any, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    outcomes: list[bool] = []
    attempt = session_manager._try_reattach_live_host

    async def recorded(*args: Any, **kwargs: Any) -> bool:
        outcomes.append(await attempt(*args, **kwargs))
        return outcomes[-1]

    monkeypatch.setattr(session_manager, "_try_reattach_live_host", recorded)
    return outcomes


@pytest.fixture
def spawns(session_manager: Any, world: _World, monkeypatch: pytest.MonkeyPatch) -> _Spawns:
    recorded = _Spawns(session_manager, world)
    monkeypatch.setattr("agent_bridge.session_manager.spawn", recorded)
    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", lambda **_kw: _client())
    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr("agent_bridge.session_resume.prepare_owned_workspace", AsyncMock())
    return recorded


@pytest.mark.asyncio
async def test_resync_retires_the_hosted_launch_before_spawning(
    session_manager: Any, world: _World, spawns: _Spawns,
) -> None:
    session = _hosted_command(session_manager, status=SessionStatus.IDLE)
    detached = AsyncMock()
    session.client = MagicMock(shutdown=detached)

    await session_manager.resync_session("s1")

    detached.assert_awaited_once()
    # The Host was stopped through its identity and retired before the spawn.
    assert spawns.calls == [(None, [(_HOST, "tok-host")])]
    assert world.kills == []
    assert _stored(session_manager) is None
    assert session.status == SessionStatus.IDLE


@pytest.mark.asyncio
async def test_resync_refuses_to_spawn_beside_an_unconfirmed_host(
    session_manager: Any, world: _World, spawns: _Spawns,
) -> None:
    world.host_stops = False
    session = _hosted_command(session_manager, status=SessionStatus.IDLE)
    session.client = MagicMock(shutdown=AsyncMock())

    with pytest.raises(LaunchFencePendingError):
        await session_manager.resync_session("s1")

    assert spawns.calls == []
    stored = _stored(session_manager)
    assert stored is not None and stored.nonce == "launch-1" and is_retiring(stored)
    assert session.status == SessionStatus.STOPPED


@pytest.mark.asyncio
async def test_a_failed_reattach_retires_the_live_host_before_the_ladder_spawns(
    session_manager: Any, world: _World, spawns: _Spawns, monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _hosted_command(session_manager, status=SessionStatus.STOPPED)
    _reconnect(session_manager, monkeypatch, "refused")
    _host_answers_liveness(world, monkeypatch)
    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", lambda **_kw: _client())
    reattached = _record_reattach(session_manager, monkeypatch)

    await session_manager.resume_session("s1", drain=False)

    # The refused reattach left the Host running and indexed; the ladder
    # stopped and retired it before its bridge-owned child was spawned.
    assert reattached == [False]
    assert spawns.calls == [(None, [(_HOST, "tok-host")])]
    assert _stored(session_manager) is None
    assert session.status == SessionStatus.IDLE


@pytest.mark.asyncio
async def test_the_ladder_never_spawns_beside_a_host_whose_exit_is_unconfirmed(
    session_manager: Any, world: _World, spawns: _Spawns, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.host_stops = False
    session = _hosted_command(session_manager, status=SessionStatus.STOPPED)
    _reconnect(session_manager, monkeypatch, "refused")
    _host_answers_liveness(world, monkeypatch)

    with pytest.raises(LaunchFencePendingError):
        await session_manager.resume_session("s1", drain=False, allow_recreate=True)

    # Every round and the recreate fallback refused: nothing was spawned and
    # the launch stays indexed as retiring for the background retry.
    assert spawns.calls == []
    stored = _stored(session_manager)
    assert stored is not None and stored.nonce == "launch-1" and is_retiring(stored)
    assert world.kills == []
    assert session.status == SessionStatus.STOPPED


@pytest.mark.asyncio
async def test_a_session_without_an_indexed_launch_spawns_without_signalling(
    session_manager: Any, world: _World, spawns: _Spawns,
) -> None:
    session = _hosted_command(session_manager, status=SessionStatus.IDLE)
    session_manager._host_index.remove("s1")
    session.client = MagicMock(shutdown=AsyncMock())

    await session_manager.resync_session("s1")

    assert spawns.calls == [(None, [])]
    assert world.signals == []


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["launch policy", "receiving workspace"])
async def test_a_relaunch_refused_before_its_spawn_leaves_the_hosted_launch_in_place(
    session_manager: Any, world: _World, spawns: _Spawns, monkeypatch: pytest.MonkeyPatch,
    refusal: str,
) -> None:
    from agent_bridge.acquisition_contract import AcquisitionRefused
    from agent_bridge.venue_launch_policy import LaunchRefusedError

    refused: Exception = (
        LaunchRefusedError("cs-1", "outside the launch window") if refusal == "launch policy"
        else AcquisitionRefused("allocation_conflict", "owner is unavailable")
    )
    path = (
        "agent_bridge.venue_launch_policy.gate_raw_codespace_spawn" if refusal == "launch policy"
        else "agent_bridge.session_resume.prepare_owned_workspace"
    )
    monkeypatch.setattr(path, AsyncMock(side_effect=refused))
    session = _hosted_command(session_manager, status=SessionStatus.IDLE)
    session.client = MagicMock(shutdown=AsyncMock())

    with pytest.raises(type(refused)):
        await session_manager.resync_session("s1")

    # Refused before anything was retired: the launch stays live and indexed.
    assert spawns.calls == [] and world.signals == [] and world.kills == []
    stored = _stored(session_manager)
    assert stored is not None and stored.nonce == "launch-1" and not is_retiring(stored)
