"""A Host record carries the start tokens observed at spawn, never re-read later.

The durable record's tokens bind every later stop to the processes the launch
started. Reading them again after the ACP handshake could adopt a replacement
process's token if the original exited and its pid was reused in between, and
a later stop would then signal that unrelated process.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import pytest
import zdd.diagnostics as diagnostics
from test_hosted_transport_launch import _TARGETS, _kill, _pid_alive, hosted_child  # noqa: F401

from agent_bridge.db import Database
from agent_bridge.hosted_transport_launch import HostedLaunchCustody
from agent_bridge.session_host.spawner import SpawnedHost
from agent_bridge.session_manager import SessionManager


@pytest.mark.asyncio
@pytest.mark.usefixtures("hosted_child")
async def test_stop_after_pid_reuse_refuses_the_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_start_time = diagnostics.process_start_time
    original: dict[int, str | None] = {}
    real_retain = HostedLaunchCustody._retain

    def retain(self: HostedLaunchCustody, spawned: SpawnedHost) -> None:
        real_retain(self, spawned)
        # From here on both pids report another process's birth, as if each
        # had exited and been reused before the ACP handshake completed.
        original.update(self._starts)

    def start_time(pid: int) -> str | None:
        return f"reused-{pid}" if pid in original else real_start_time(pid)

    monkeypatch.setattr(HostedLaunchCustody, "_retain", retain)
    monkeypatch.setattr(diagnostics, "process_start_time", start_time)
    db = Database(tmp_path / "s.db")
    mgr = SessionManager(db, session_host_state_dir=str(tmp_path / "hosts"))
    host_pid = child_pid = None
    try:
        session = await asyncio.wait_for(mgr.start_session(_TARGETS["ssh"]()), timeout=30)
        assert mgr._host_index is not None
        rec = mgr._host_index.get(session.session_id)
        assert rec is not None
        host_pid, child_pid = rec.host_pid, rec.child_pid

        assert rec.extra["host_process_start"] == original[host_pid]
        assert rec.extra["child_process_start"] == original[child_pid]
        assert original[host_pid] and original[child_pid]

        refused = mgr._reap_host_record(rec, "stop requested")

        assert sorted(refused) == sorted([child_pid, host_pid])
        assert _pid_alive(child_pid) and _pid_alive(host_pid)
    finally:
        _kill(child_pid, host_pid)
        db.close()
