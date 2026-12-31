"""Session Host index transactions an async path awaits run off the event loop.

A contended HostIndex lock is a bounded ``time.sleep`` poll. Waiting for it on
the event loop would stall every other session. ``contended_host_index``
holds the real lock until another coroutine has run, so a transaction waiting
on the loop starves that coroutine and times out, while one waiting in a
worker thread commits as soon as the lock is released. A cancellation is held
until the transaction finishes, its outcome is settled, then re-raised.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge.db import Database
from agent_bridge.session_host.host_index import HostIndex, HostRecord, launch_identity
from agent_bridge.session_host_launch_custody import UnownedLaunch
from agent_bridge.session_host_launch_fence import LaunchFencePendingError
from agent_bridge.session_manager import SessionManager


@pytest.fixture
def manager(tmp_db: Database, tmp_path: Path) -> SessionManager:
    return SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))


def _record(nonce: str = "nonce") -> HostRecord:
    return HostRecord(
        session_id="s1", port=49_990, host_pid=999_950, child_pid=999_951,
        host_version="test", state_file="host.json", created_at=time.time(), nonce=nonce,
        extra={"hosted_transport": "command"},
    )


def _manual(rec: HostRecord) -> HostRecord:
    return dataclasses.replace(rec, extra={**rec.extra, "manual_permissions": True})


def _durable(manager: SessionManager) -> HostRecord | None:
    assert manager._host_index is not None
    return HostIndex(manager._host_index._path).get("s1")


def _spawned() -> Any:
    return SimpleNamespace(
        local_port=49_991, host_pid=os.getpid(), child_pid=os.getpid(), protocol_version=1,
        state_file="host.json", nonce="registered", boundary="local", endpoint={},
    )


Operation = Callable[[SessionManager, HostRecord], Awaitable[Any]]
_OPERATIONS: dict[str, Operation] = {
    "fenced commit": lambda m, rec: m._fence_launch_off_loop("s1", rec, replacement=_manual(rec)),
    "retirement": lambda m, rec: m._retire_index_launch_off_loop(rec),
    "strict read": lambda m, _rec: m._admitted_record_off_loop("s1"),
    "registration": lambda m, _rec: m._register_host_launch_off_loop(_spawned(), "s1"),
    "resume mark": lambda m, _rec: m._clear_resume_flag("s1"),
}


def _registered(manager: SessionManager, operation: str) -> HostRecord:
    assert manager._host_index is not None
    rec = _record()
    if operation == "resume mark":
        rec = dataclasses.replace(rec, resume_on_reattach=True)
    manager._host_index.register(rec)
    return rec


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", list(_OPERATIONS))
async def test_a_contended_index_never_stalls_the_event_loop(
    manager: SessionManager, contended_host_index: Any, operation: str,
) -> None:
    assert manager._host_index is not None
    rec = _registered(manager, operation)

    async with contended_host_index(manager._host_index) as held:
        result = await asyncio.wait_for(_OPERATIONS[operation](manager, rec), timeout=10)
        # The lock was released only because another coroutine kept running.
        assert held.released and held.ticks == 5

    durable = _durable(manager)
    if operation == "fenced commit":
        assert durable is not None and durable.extra.get("manual_permissions") is True
    elif operation == "retirement":
        assert result is True and durable is None
    elif operation == "strict read":
        assert launch_identity(result) == launch_identity(rec)
    elif operation == "resume mark":
        assert durable is not None and durable.resume_on_reattach is False
    else:
        assert durable is not None and durable.nonce == "registered"


class _Unowned:
    """A launch only its starting caller holds: its front, and what reaped it."""

    def __init__(self) -> None:
        self.closed: list[str] = []
        self.reaped: list[str] = []
        self.spawned = _spawned()
        self.spawned.aclose = self._closer("spawned")
        self.sock = SimpleNamespace(close=self._closer("sock"))
        self.streams = SimpleNamespace(aclose=self._closer("streams"))

    def _closer(self, name: str) -> Callable[[], Awaitable[None]]:
        async def close() -> None:
            self.closed.append(name)

        return close

    async def register(self, manager: SessionManager) -> None:
        """What the connector does: index the launch, settling it on any exit."""
        custody = UnownedLaunch(manager, "s1", None)
        custody.spawned, custody.sock, custody.streams = self.spawned, self.sock, self.streams
        try:
            await custody.register({})
        except BaseException as exc:
            await custody.roll_back(exc)
            raise

    async def reap(self, rec: HostRecord, reason: str) -> dict[str, Any]:
        # The pins name this test process: record the reap, signal nothing.
        self.reaped.append(rec.nonce)
        return {"reaped": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", [*_OPERATIONS, "unowned registration"])
async def test_a_cancelled_transaction_commits_and_settles_before_the_cancellation(
    manager: SessionManager, contended_host_index: Any, operation: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert manager._host_index is not None
    rec = _registered(manager, operation)
    applied: list[bool] = []
    unowned = _Unowned()
    monkeypatch.setattr(manager, "_reap_launch", unowned.reap)

    async with contended_host_index(manager._host_index) as held:
        pending: Awaitable[Any]
        if operation == "fenced commit":
            pending = manager._fence_launch_off_loop(
                "s1", rec, replacement=_manual(rec), apply=lambda: applied.append(held.released),
            )
        elif operation == "unowned registration":
            pending = unowned.register(manager)
        else:
            pending = _OPERATIONS[operation](manager, rec)
        task = asyncio.ensure_future(pending)
        await asyncio.sleep(0.03)  # the transaction is waiting for the lock
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=10)
        # Held until the transaction finished, never abandoned mid-commit.
        assert held.released

    durable = _durable(manager)
    if operation == "fenced commit":
        # ``apply`` ran once, after the commit and before the cancellation.
        assert applied == [True]
        assert durable is not None and durable.extra.get("manual_permissions") is True
    elif operation == "retirement":
        assert durable is None
    elif operation == "strict read":
        assert durable is not None and launch_identity(durable) == launch_identity(rec)
    elif operation == "registration":
        # An owner holds the launch: it is indexed, never left running unindexed.
        assert durable is not None and durable.nonce == "registered"
    elif operation == "resume mark":
        assert durable is not None and durable.resume_on_reattach is False
    else:
        # No caller will ever hold it: reaped through its committed record and
        # its front closed before the cancellation was re-raised.
        assert unowned.reaped == ["registered"]
        assert sorted(unowned.closed) == ["sock", "spawned", "streams"]


@pytest.mark.asyncio
async def test_a_superseded_launch_is_refused_and_applies_nothing(
    manager: SessionManager,
) -> None:
    assert manager._host_index is not None
    standing = _record("standing")
    manager._host_index.register(standing)
    stale = _record("stale")
    applied: list[str] = []

    with pytest.raises(LaunchFencePendingError) as refused:
        await manager._fence_launch_off_loop(
            "s1", stale, replacement=_manual(stale), apply=lambda: applied.append("fence"),
        )
    assert refused.value.superseded
    assert not await manager._retire_index_launch_off_loop(
        stale, apply=lambda: applied.append("retire"),
    )

    assert applied == []
    durable = _durable(manager)
    assert durable is not None and durable.nonce == "standing"
    assert "manual_permissions" not in durable.extra
