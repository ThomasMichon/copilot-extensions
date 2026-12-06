"""A hosted transport is retired off the event loop, from one census.

Reaping a hosted transport walks ``/proc`` for the child's tree, reads each
member's identity and permission, and sends identity-bound signals. That
blocking work runs in a worker thread, from a single descendant snapshot;
the Host index record, bridge lock and reattach bookkeeping are settled back
on the event loop, and a record replaced meanwhile by a new launch is kept.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent_bridge import bridge_lock, hosted_cleanup_pending
from agent_bridge import hosted_transport_launch as htl
from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.hosted_transport_launch import HostedRetirement
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_manager import SessionManager
from agent_remote_driver.session_host.protocol import PROTOCOL_VERSION

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")


@pytest.fixture
def manager(tmp_path: Path) -> Iterator[SessionManager]:
    db = Database(tmp_path / "s.db")
    try:
        yield SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    finally:
        db.close()


def _sleeper() -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])


@pytest.fixture
def sleepers() -> Iterator[list[subprocess.Popen[bytes]]]:
    procs: list[subprocess.Popen[bytes]] = []
    try:
        yield procs
    finally:
        for proc in procs:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(5)


def _hosted_record(session_id: str, host_pid: int, child_pid: int, **extra: Any) -> HostRecord:
    from zdd.diagnostics import process_start_time

    return HostRecord(
        session_id=session_id, port=1, host_pid=host_pid, child_pid=child_pid,
        protocol_version=PROTOCOL_VERSION,
        extra={
            "hosted_transport": "command",
            "host_process_start": process_start_time(host_pid),
            "child_process_start": process_start_time(child_pid),
            **extra,
        },
    )


def _index(manager: SessionManager) -> Any:
    index = manager._host_index
    assert index is not None
    return index


@pytest.mark.asyncio
async def test_census_and_signals_run_off_loop_bookkeeping_on_loop(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads: dict[str, int] = {}
    rec = HostRecord(
        session_id="s1", port=1, host_pid=1001, child_pid=1002,
        extra={"hosted_transport": "ssh", "host_process_start": "h", "child_process_start": "c"},
    )
    index = _index(manager)
    index.register(rec)

    def census(pid: int, start: str | None) -> list[tuple[int, str | None, bool]]:
        threads["census"] = threading.get_ident()
        return [(pid, start, False)]

    def terminate(pid: int, _start: str | None) -> str:
        threads.setdefault("signal", threading.get_ident())
        return "pidfd"

    def ledger(*_args: Any, **_kwargs: Any) -> None:
        threads["ledger"] = threading.get_ident()

    real_remove = index.remove

    def remove(session_id: str) -> bool:
        threads["index"] = threading.get_ident()
        return bool(real_remove(session_id))

    def lock(_session_id: str) -> None:
        threads["lock"] = threading.get_ident()

    monkeypatch.setattr(htl, "_process_gone", lambda _pid: False)
    monkeypatch.setattr(htl, "_tree_census", census)
    monkeypatch.setattr(htl, "terminate_retained", terminate)
    monkeypatch.setattr("agent_remote_driver.session_host.osutil.reap_zombie", lambda _pid: None)
    monkeypatch.setattr(hosted_cleanup_pending, "record", ledger)
    monkeypatch.setattr(index, "remove", remove)
    monkeypatch.setattr(bridge_lock, "remove_sync", lock)
    manager._disconnected_reattach_failures["s1"] = 3

    retired = await manager._reap_host_record_async(rec, "stop")

    loop_thread = threading.get_ident()
    assert retired == HostedRetirement(signalled=[1002, 1001], denied=[], refused=[])
    assert {threads[k] == loop_thread for k in ("census", "signal", "ledger")} == {False}
    assert threads["index"] == loop_thread
    assert threads["lock"] == loop_thread
    assert index.get("s1") is None
    assert "s1" not in manager._disconnected_reattach_failures


@pytest.mark.asyncio
async def test_record_replaced_during_the_offloop_window_is_kept(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = HostRecord(session_id="s1", port=1, host_pid=1001, child_pid=1002,
                     extra={"hosted_transport": "ssh"})
    new = HostRecord(session_id="s1", port=2, host_pid=2001, child_pid=2002,
                     extra={"hosted_transport": "ssh"})
    index = _index(manager)
    index.register(old)

    def retire_while_relaunched(rec: Any) -> HostedRetirement:
        assert rec is old
        index.register(new)
        return HostedRetirement([1002, 1001], [], [])

    lock = MagicMock()
    monkeypatch.setattr(htl, "retire_hosted_record", retire_while_relaunched)
    monkeypatch.setattr(bridge_lock, "remove_sync", lock)
    manager._disconnected_reattach_failures["s1"] = 1

    await manager._reap_host_record_async(old, "stop")

    current = index.get("s1")
    assert current is not None and current.host_pid == 2001
    lock.assert_not_called()
    assert manager._disconnected_reattach_failures["s1"] == 1


@pytest.mark.asyncio
async def test_record_already_gone_still_clears_its_lock(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = HostRecord(session_id="s1", port=1, host_pid=1001, child_pid=1002,
                     extra={"hosted_transport": "ssh"})
    lock = MagicMock()
    monkeypatch.setattr(htl, "retire_hosted_record", lambda _rec: HostedRetirement([], [], []))
    monkeypatch.setattr(bridge_lock, "remove_sync", lock)

    await manager._reap_host_record_async(rec, "stop")

    lock.assert_called_once_with("s1")


@pytest.mark.asyncio
async def test_non_hosted_record_keeps_the_synchronous_reap(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> None:
    rec = HostRecord(session_id="s1", port=1, host_pid=1001, child_pid=1002)
    sync_reap = MagicMock(return_value=[])
    retire = MagicMock()
    monkeypatch.setattr(manager, "_reap_host_record", sync_reap)
    monkeypatch.setattr(htl, "retire_hosted_record", retire)

    assert await manager._reap_host_record_async(rec, "stop") is None

    sync_reap.assert_called_once_with(rec, "stop")
    retire.assert_not_called()


@linux_only
@pytest.mark.asyncio
async def test_stop_walks_the_child_tree_once_and_retires_it(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
    sleepers: list[subprocess.Popen[bytes]],
) -> None:
    from agent_remote_driver.session_host import osutil

    child_src = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "time.sleep(60)\n"
    )
    host = _sleeper()
    child = subprocess.Popen([sys.executable, "-c", child_src])
    sleepers.extend([host, child])
    real_walk = osutil._posix_descendant_pids
    for _ in range(50):
        grandchildren = real_walk(child.pid)
        if grandchildren:
            break
        threading.Event().wait(0.1)
    assert grandchildren
    walks: list[tuple[int, int]] = []

    def counted_walk(pid: int) -> list[int]:
        walks.append((pid, threading.get_ident()))
        return real_walk(pid)

    monkeypatch.setattr(osutil, "_posix_descendant_pids", counted_walk)
    rec = _hosted_record("s1", host.pid, child.pid)
    _index(manager).register(rec)
    session = SimpleNamespace(event_log=EventLog())

    exited = await manager._reap_local_host(session, rec, "explicit stop")

    assert exited is True
    assert [pid for pid, _ in walks] == [child.pid]
    assert walks[0][1] != threading.get_ident()
    assert child.wait(5) is not None and host.wait(5) is not None
    assert htl.wait_gone(grandchildren, 5.0)
    assert _index(manager).get("s1") is None
    reaped = [e.data for e in session.event_log.get_events() if e.event == "hosted_transport_reaped"]
    assert reaped and reaped[0]["exited"] is True


@linux_only
@pytest.mark.asyncio
@pytest.mark.parametrize("incompatible", [False, True])
async def test_startup_recovery_reaps_hosted_records_through_the_offloop_path(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch,
    sleepers: list[subprocess.Popen[bytes]], incompatible: bool,
) -> None:
    host = _sleeper()
    child = _sleeper()
    sleepers.extend([host, child])
    rec = _hosted_record("orphan", host.pid, child.pid)
    if incompatible:
        child.kill()
        child.wait(5)
        rec.protocol_version = PROTOCOL_VERSION + 1000
    _index(manager).register(rec)
    offloop = AsyncMock(return_value=HostedRetirement([], [], []))
    sync_reap = MagicMock(return_value=[])
    monkeypatch.setattr(manager, "_reap_host_record_async", offloop)
    monkeypatch.setattr(manager, "_reap_host_record", sync_reap)

    await manager.reattach_session_hosts(claim_hosts=False, recover_cold=False)

    offloop.assert_awaited_once()
    assert offloop.await_args is not None
    assert offloop.await_args.args[0].session_id == "orphan"
    sync_reap.assert_not_called()
