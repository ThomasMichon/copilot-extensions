"""A deleted inherited row's orphan Host is reaped by identity, off the serving loop."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from zdd import diagnostics

from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.passive_maintenance import refresh_inherited_sessions
from agent_bridge.session_host.host_index import HostIndex, HostRecord
from agent_bridge.session_manager import SessionManager

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="uses Linux birth identities of a real child")

_DEAD_OWNER_PID = 4_194_000


@pytest.fixture
def victim() -> Iterator[subprocess.Popen[bytes]]:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()


def _orphaned(tmp_path: Path, pid: int, births: dict[str, Any]) -> tuple[Database, SessionManager, str]:
    """A passive snapshot whose durable row the predecessor deleted while its Host record remained."""
    (tmp_path / "hosts").mkdir()
    db = Database(str(tmp_path / "sessions.db"))
    sid = "gc-deleted"
    db.create_session(sid, sid, None, str(tmp_path), "local", "running", time.time())
    EventLog(db=db, session_id=sid).append("agent_message", {"text": "working"})
    db.flush()
    manager = SessionManager(db, read_only_rehydrate=True)
    for session in manager.list_sessions():
        session.awaiting_maintenance_refresh = True
    assert manager._host_index is not None
    manager._host_index.register(HostRecord(
        sid, 9001, pid, pid, owner_generation="exited-predecessor", owner_pid=_DEAD_OWNER_PID, extra=births,
    ))
    db.delete_session(sid)
    db.flush()
    return db, manager, sid


def _exited(proc: subprocess.Popen[bytes]) -> bool:
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        return False
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["matching", "reused-pid", "missing"])
async def test_deleted_row_orphan_host_is_signalled_only_by_its_recorded_identity(
    tmp_path: Path, victim: subprocess.Popen[bytes], evidence: str,
) -> None:
    birth = diagnostics.process_start_time(victim.pid)
    assert birth is not None
    births = {
        "matching": {"host_process_start": birth, "child_process_start": birth},
        # The recorded Host exited and an unrelated process now holds its PID.
        "reused-pid": {"host_process_start": "1", "child_process_start": "1"},
        "missing": {},
    }[evidence]
    db, manager, sid = _orphaned(tmp_path, victim.pid, births)
    try:
        await refresh_inherited_sessions(manager, lambda: True)
        assert manager.get_session(sid) is None
        durable = HostIndex(tmp_path / "hosts" / "index.json").get(sid)
        if evidence == "matching":
            assert _exited(victim) and durable is None
        else:
            assert victim.poll() is None
            # A reused PID proves the original is gone; missing evidence leaves the record to the sweeps.
            assert (durable is None) == (evidence == "reused-pid")
    finally:
        db.close()


@pytest.mark.asyncio
async def test_blocked_orphan_cleanup_runs_off_the_serving_loop_outside_the_transaction(
    tmp_path: Path, victim: subprocess.Popen[bytes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    birth = diagnostics.process_start_time(victim.pid)
    db, manager, sid = _orphaned(tmp_path, victim.pid, {"host_process_start": birth, "child_process_start": birth})
    entered, release = threading.Event(), threading.Event()
    seen: dict[str, bool] = {}
    original = HostIndex.retiring_current
    loop_thread = threading.current_thread()

    @contextmanager
    def blocked(self: HostIndex, expected: HostRecord) -> Iterator[bool]:
        seen["on_loop"] = threading.current_thread() is loop_thread
        entered.set()
        release.wait(5)
        with original(self, expected) as admitted:
            yield admitted

    monkeypatch.setattr(HostIndex, "retiring_current", blocked)
    try:
        task = asyncio.create_task(refresh_inherited_sessions(manager, lambda: True))
        for _ in range(200):
            if entered.is_set():
                break
            await asyncio.sleep(0.01)
        # The loop keeps serving and other writers commit while the cleanup waits on the Host index.
        assert entered.is_set() and not release.is_set() and seen == {"on_loop": False}
        db.create_session("unrelated", "unrelated", None, str(tmp_path), "local", "idle", time.time())
        db.flush()
        assert manager.get_session(sid) is None
        release.set()
        await asyncio.wait_for(task, 10)
        assert _exited(victim)
    finally:
        release.set()
        db.close()


def _children(pid: int) -> list[int]:
    found = []
    for entry in Path("/proc").iterdir():
        try:
            stat = (entry / "stat").read_bytes()
        except (OSError, ValueError):
            continue
        if entry.name.isdigit() and int(stat[stat.rfind(b")") + 2:].split()[1]) == pid:
            found.append(int(entry.name))
    return found


def _gone(pid: int) -> bool:
    for _ in range(500):
        try:
            state = Path(f"/proc/{pid}/stat").read_bytes()
        except OSError:
            return True
        if state[state.rfind(b")") + 2:].split()[0] == b"Z":
            return True
        time.sleep(0.01)
    return False


@pytest.mark.asyncio
async def test_orphan_reap_also_signals_the_childs_descendants_by_identity(tmp_path: Path) -> None:
    """MCP bridges and sub-agents under the copilot child are reaped with it, not orphaned to init."""
    child = subprocess.Popen(["sh", "-c", "sleep 600 & wait"])
    grandchild = 0
    try:
        for _ in range(500):
            found = _children(child.pid)
            if found:
                grandchild = found[0]
                break
            time.sleep(0.01)
        birth = diagnostics.process_start_time(child.pid)
        assert grandchild and birth is not None
        db, manager, sid = _orphaned(
            tmp_path, child.pid, {"host_process_start": birth, "child_process_start": birth})
        try:
            await refresh_inherited_sessions(manager, lambda: True)
            assert _exited(child)
            assert _gone(grandchild)
            assert HostIndex(tmp_path / "hosts" / "index.json").get(sid) is None
        finally:
            db.close()
    finally:
        child.kill()
        child.wait()
        if grandchild and not _gone(grandchild):
            os.kill(grandchild, signal.SIGTERM)
