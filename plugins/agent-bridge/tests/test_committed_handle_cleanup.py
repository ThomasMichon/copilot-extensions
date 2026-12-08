"""Handles a committed launch fence detached are torn down even through a cancellation.

Once a launch fence commits, its ``apply`` has taken the launch's forward and
relay supervisors out of the manager's maps and no indexed launch is left to
drive a later cleanup. An index transaction holds a cancellation (a caller's
deadline, the startup reattach deadline, a shutdown) until it finishes and
re-raises it right after the commit, so the owed teardown must run before
that cancellation propagates. ``contended_host_index`` holds the index lock
long enough for the cancellation to land while the transaction waits.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge.db import Database
from agent_bridge.session_host.host_index import HostIndex, HostRecord
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


@pytest.fixture
def manager(tmp_db: Database, tmp_path: Path) -> SessionManager:
    return SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))


class _Proc:
    returncode = None

    def __init__(self) -> None:
        self.killed = False

    def kill(self) -> None:
        self.killed = True


class _Relay:
    def __init__(self, block: asyncio.Event | None = None) -> None:
        self.block = block
        self.entered = asyncio.Event()
        self.stopped = self.killed = False

    async def stop(self) -> None:
        self.entered.set()
        if self.block is not None:
            await self.block.wait()
        self.stopped = True

    def stop_nowait(self) -> None:
        self.killed = True


class _Forward:
    def __init__(self) -> None:
        self._proc = _Proc()
        self.cancelled = False

    async def cancel(self) -> None:
        self.cancelled = True


def _install(
    manager: SessionManager, rec: HostRecord, relay: _Relay | None = None,
) -> tuple[_Forward, _Relay]:
    assert manager._host_index is not None
    manager._host_index.register(rec)
    fwd, relay = _Forward(), relay or _Relay()
    manager._forwards[rec.session_id] = fwd
    manager._relays[rec.session_id] = [relay]
    return fwd, relay


def _record(**kw: Any) -> HostRecord:
    return HostRecord(
        session_id="s1", port=49_990, host_pid=999_950, child_pid=999_951,
        host_version="test", state_file="host.json", created_at=time.time(), nonce="nonce", **kw,
    )


def _durable(manager: SessionManager) -> HostRecord | None:
    assert manager._host_index is not None
    return HostIndex(manager._host_index._path).get("s1")


def _assert_killed(manager: SessionManager, fwd: _Forward, relay: _Relay) -> None:
    assert relay.killed, "the detached relay supervisor was abandoned"
    assert fwd._proc.killed, "the detached forward was abandoned"
    assert "s1" not in manager._forwards and "s1" not in manager._relays


@pytest.mark.asyncio
async def test_a_cancelled_prune_still_tears_down_the_retired_launchs_handles(
    manager: SessionManager, contended_host_index: Any,
) -> None:
    assert manager._host_index is not None
    rec = _record()
    fwd, relay = _install(manager, rec)

    async with contended_host_index(manager._host_index) as held:
        task = asyncio.ensure_future(manager._prune_failed_reattach(rec))
        await asyncio.sleep(0.03)  # the retirement is waiting for the lock
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        assert held.released

    assert _durable(manager) is None
    _assert_killed(manager, fwd, relay)


@pytest.mark.asyncio
async def test_a_startup_deadline_during_index_contention_tears_down_the_handles(
    manager: SessionManager, contended_host_index: Any,
) -> None:
    assert manager._host_index is not None
    rec = _record()
    fwd, relay = _install(manager, rec)

    async with contended_host_index(manager._host_index):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(manager._prune_failed_reattach(rec), timeout=0.03)

    assert _durable(manager) is None
    _assert_killed(manager, fwd, relay)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["failed-reattach prune", "forward drop"])
async def test_a_cancellation_during_the_graceful_stop_kills_the_handles(
    manager: SessionManager, operation: str,
) -> None:
    rec = _record()
    fwd, relay = _install(manager, rec, _Relay(block=asyncio.Event()))
    if operation == "forward drop":
        task = asyncio.ensure_future(manager._drop_forward("s1"))
    else:
        task = asyncio.ensure_future(manager._prune_failed_reattach(rec))
    await asyncio.wait_for(relay.entered.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)

    if operation != "forward drop":
        assert _durable(manager) is None
    _assert_killed(manager, fwd, relay)


def _remote() -> HostRecord:
    return _record(boundary="codespace", endpoint={"host_alias": "cs-one"})


async def _owned_spawn(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch, rec: HostRecord,
) -> None:
    async def admitted(_session: Any) -> HostRecord:
        return rec

    monkeypatch.setattr(manager, "_admit_relaunch", admitted)
    target = SpawnTarget(type="command", spawn_command=["provider", "--stdio"])
    await manager._retire_before_owned_spawn(SimpleNamespace(session_id="s1", target=target))


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["owned relaunch retirement", "explicit stop reap"])
async def test_a_cancelled_remote_retirement_kills_the_handles_and_keeps_the_retry(
    manager: SessionManager, contended_host_index: Any, monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    assert manager._host_index is not None
    rec = _remote()
    fwd, relay = _install(manager, rec)
    if operation == "owned relaunch retirement":
        pending = _owned_spawn(manager, monkeypatch, rec)
    else:
        pending = manager._reap_remote_launch(SimpleNamespace(session_id="s1"), rec)

    async with contended_host_index(manager._host_index):
        task = asyncio.ensure_future(pending)
        await asyncio.sleep(0.03)  # the retiring marker is waiting for the lock
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)

    durable = _durable(manager)
    assert durable is not None and durable.extra.get("retiring") is True
    # The far-side stop was never asked for: the heartbeat still owes it.
    assert manager._retirement_book().pending(durable)
    _assert_killed(manager, fwd, relay)


def _codespace_session(manager: SessionManager, db: Database, session_id: str) -> Session:
    target = SpawnTarget(type="codespace")
    session = Session(session_id, "codespace", target)
    session.status = SessionStatus.IDLE
    manager._sessions[session_id] = session
    db.create_session(
        session_id=session_id, name=session.name, agent_name=None, caller_id=None,
        target_dir=None, target_type="codespace", status=SessionStatus.IDLE.value,
        now=1, target_json=target.to_json(),
    )
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["stop", "end"])
async def test_a_cancelled_relay_stop_still_retires_the_detached_relay(
    manager: SessionManager, tmp_db: Database, ending: str,
) -> None:
    """Once popped from the map nothing else retires it, so a cancellation kills it."""
    session = _codespace_session(manager, tmp_db, "s1")
    _codespace_session(manager, tmp_db, "other")
    relay, other = _Relay(block=asyncio.Event()), _Relay()
    manager._relays["s1"] = [relay]
    manager._relays["other"] = [other]
    if ending == "end":
        session.status = SessionStatus.FAILED
        task = asyncio.ensure_future(manager.end_session("s1", force=True))
    else:
        task = asyncio.ensure_future(manager.stop_session("s1", force=True))

    await asyncio.wait_for(relay.entered.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)

    assert relay.killed, "the detached relay supervisor was abandoned"
    assert "s1" not in manager._relays
    assert not (other.killed or other.stopped)
    assert manager._relays["other"] == [other]
