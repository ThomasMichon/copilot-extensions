"""Refresh a passive frontend's inherited metadata once it owns session maintenance."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
import logging
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import TYPE_CHECKING, Any

from single_instance_lease import AlreadyRunningError
from single_instance_lease.supersession import pid_alive
from zdd import diagnostics, process_exit, routing
from zdd.claims import ClaimConflict, decide_acquire
from zdd.diagnostics import process_start_time

from . import restart_stop
from .app_lifecycle import settled_thread_call
from .db import Database
from .passive_refresh import InheritedRefresh, RefreshTarget
from .session_host.host_index import HostIndex, HostRecord
from .session_manager import DaemonDrainingError
from .session_status import SessionStatus

if TYPE_CHECKING:
    from .session_manager import Session, SessionManager

log = logging.getLogger("agent-bridge")


def may_refresh_inherited(
    db: Database, index: HostIndex, generation: str, row: dict[str, Any], on_acquired: Callable[[HostRecord], None],
) -> bool:
    """Admit metadata, not a launch. Return newly acquired claims via the callback.

    The caller must already have established that the predecessor frontend
    exited. An absent Host record then means no Host remains to reattach.
    """
    status = row["status"]
    if status in {SessionStatus.ENDED.value, SessionStatus.FAILED.value}:
        return True
    sid = row["id"]
    dormant = status == SessionStatus.STOPPED.value and (
        row["runtime_custody_json"] is not None or not row["background_recovery_enabled"]
    )
    record = index.get(sid)
    if row["cold_recovery_stop_token"] is not None or row["runtime_custody_json"] is not None:
        # Stop intent or custody: admit metadata without claiming; the caller then applies cold-start semantics.
        # A live other generation still owning the Host may run it, so its claim remains a fence.
        return not live_other_owner(record, generation)
    if dormant and (record is None or not db.has_stopped_host_receipt(row, record)):
        return True
    if db.retained_recovery_held(sid):
        return dormant
    if record is None:
        return True
    try:
        if record.boundary == "local":
            exited = []
            for name in ("host", "child"):
                birth = record.extra.get(f"{name}_process_start")
                if not isinstance(birth, str) or not birth:
                    return False
                exited.append(process_exit.observe_original_exit(getattr(record, f"{name}_pid"), birth))
            if any(exited):
                if not all(exited):
                    return False
                removed = index.release_exited_local(
                    record, inherited_by=generation, settle=lambda locked: db.settle_exited_inherited_host(row, locked),
                )
                # First settlement changes RUNNING/IDLE to STOPPED: reread before publishing.
                return dormant and removed
        if dormant:
            return False
        index.claim(sid, generation=generation, owner_pid=os.getpid(), pid_alive=pid_alive,
                    expected=record, on_acquired=on_acquired)
    except (ClaimConflict, KeyError):
        return False
    except (OSError, ValueError, NotImplementedError) as exc:
        log.warning("Deferring inherited session %s: %s", sid, exc)
        return False
    return True


def live_other_owner(record: HostRecord | None, generation: str) -> bool:
    try:
        decide_acquire(record, key=record.session_id if record else "", generation=generation,
                       owner_pid=os.getpid(), pid_alive=pid_alive)
    except ClaimConflict:
        return True
    return False


def _prepare(
    db: Database, index: HostIndex, generation: str, sid: str, route: Callable[[], bool],
    on_acquired: Callable[[HostRecord], None], target: RefreshTarget,
) -> InheritedRefresh | None:
    if not route():
        return None
    index.refresh(strict=True)
    row = db.get_session(sid)
    if row is None:
        return InheritedRefresh(None, index.get(sid), target=target) if route() else None
    if not may_refresh_inherited(db, index, generation, row, on_acquired):
        return None
    host = index.get(sid)
    result = InheritedRefresh.read(db, row, host, target=target)
    index.refresh(strict=True)
    return result if host == index.get(sid) and route() else None


async def refresh_inherited_sessions(manager: SessionManager, route: Callable[[], bool]) -> None:
    """Serialize each inherited snapshot's refresh with this frontend's local session work."""
    index = manager._host_index
    if index is None:
        return
    for session in manager.list_sessions():
        if not session.awaiting_maintenance_refresh or session.metadata_in_use(include_readers=False):
            continue
        sid = session.session_id
        orphan: HostRecord | None = None
        try:
            async with session._turn_start_lock, session._lifecycle_lock:
                if session.event_log is None or manager.get_session(sid) is not session:
                    continue
                target = RefreshTarget.capture(session)
                expected = index.get(sid)
                worker_index = index.independent_cache()
                acquired: list[HostRecord] = []
                try:
                    prepared = await settled_thread_call(
                        _prepare, manager.db, worker_index, manager._generation_id, sid, route,
                        acquired.append, target,
                    )
                    if (prepared is not None and manager.get_session(sid) is session
                            and session.awaiting_maintenance_refresh
                            and index.accept_prepared(sid, expected, prepared.host)):
                        # This task holds the turn and lifecycle locks; they do not mark local use.
                        manager._rehydrate(merge=True, session_id=sid, prepared=prepared, owns_refresh_locks=True)
                        if prepared.row is None and manager.get_session(sid) is None:
                            orphan = prepared.host
                        elif not session.awaiting_maintenance_refresh:
                            acquired.clear()
                            _stop_blocked_restart(manager, session)
                finally:
                    # Claims taken only for an abandoned preparation must not outlive it.
                    for record in acquired:
                        await settled_thread_call(worker_index.release, sid, manager._generation_id, expected=record)
        except (AlreadyRunningError, OSError, ValueError, sqlite3.Error):
            log.warning("Session %s refresh deferred", sid, exc_info=True)
        if orphan is not None:
            # Outside the DB transaction and session locks, and off the serving loop.
            try:
                if await settled_thread_call(reap_deleted_session_host, index.independent_cache(), manager._generation_id,
                                             orphan):
                    index.accept_prepared(sid, orphan, None)
            except (AlreadyRunningError, OSError, ValueError):
                log.warning("Orphan Session Host for deleted session %s left to the sweeps", sid, exc_info=True)


class _KeepRecord(Exception):
    pass


def reap_deleted_session_host(index: HostIndex, generation: str, record: HostRecord | None) -> bool:
    """Treat a deleted durable row as cold start does: a live local Host with no adoptable session is reaped.

    Signals only through OS objects bound to the recorded birth identities, and drops the record only once
    each original process was signalled or is proven gone. Missing identity evidence, remote and dead
    records, and container or Codespace locks are left to the existing sweeps. Returns True if removed.
    """
    if record is None or record.boundary != "local" or live_other_owner(record, generation):
        return False
    births = [(pid, record.extra.get(f"{name}_process_start"))
              for name, pid in (("child", record.child_pid), ("host", record.host_pid))]
    if not all(isinstance(birth, str) and birth and pid > 0 for pid, birth in births):
        log.warning("Orphan Session Host for deleted session %s has no identity evidence; not signalled",
                    record.session_id)
        return False
    with contextlib.suppress(_KeepRecord), index.retiring_current(record) as admitted:
        if not admitted:
            return False
        # POSIX tree-kill parity with the cold-start reap: MCP bridges and sub-agents must not orphan.
        roots = {pid for pid, _ in births}
        descendants: dict[tuple[int, str], None] = {}
        for root, root_birth in births:
            assert isinstance(root_birth, str)
            descendants.update(dict.fromkeys(
                d for d in _identity_bound_descendants(root, root_birth) if d[0] not in roots))
        for descendant, descendant_birth in descendants:
            diagnostics.terminate_pid_if_identity(descendant, descendant_birth)
        for pid, birth in births:
            assert isinstance(birth, str)
            if not diagnostics.terminate_pid_if_identity(pid, birth).get("killed") \
                    and not _original_exited(pid, birth):
                log.warning("Orphan Session Host %s pid %s not signalled; record kept", record.session_id, pid)
                raise _KeepRecord
        log.info("Reaped orphan Session Host for deleted session %s", record.session_id)
        with contextlib.suppress(Exception):
            from . import bridge_lock
            bridge_lock.remove_sync(record.session_id)
        return True
    return False


def _proc_stat(pid: int) -> tuple[int, int] | None:
    """``(ppid, start ticks)`` from one read of ``/proc/<pid>/stat``, or None."""
    try:
        data = Path(f"/proc/{pid}/stat").read_bytes()
        rest = data[data.rfind(b")") + 2:].split()
        return int(rest[1]), int(rest[19])
    except (OSError, ValueError, IndexError):
        return None


def _identity_bound_descendants(pid: int, birth: str) -> list[tuple[int, str]]:
    """Linux descendants of the verified process ``pid``, deepest first, each with its own birth identity.

    Each descendant comes from a single stat read naming a parent already in the verified tree and a start
    no earlier than that parent's, so a reused PID is never adopted; the root is re-verified afterwards.
    Callers still signal each one only through an OS object bound to the returned birth.
    """
    root = _proc_stat(pid) if sys.platform.startswith("linux") else None
    if root is None or str(root[1]) != birth:
        return []
    children: dict[int, list[tuple[int, int]]] = {}
    with contextlib.suppress(OSError):
        for entry in os.listdir("/proc"):
            stat = _proc_stat(int(entry)) if entry.isdigit() else None
            if stat is not None:
                children.setdefault(stat[0], []).append((int(entry), stat[1]))
    verified = {pid: root[1]}
    order: list[tuple[int, str]] = []
    queue = [pid]
    while queue:
        parent = queue.pop(0)
        for child, start in children.get(parent, ()):
            if child not in verified and start >= verified[parent]:
                verified[child] = start
                order.append((child, str(start)))
                queue.append(child)
    again = _proc_stat(pid)
    return order[::-1] if again is not None and str(again[1]) == birth else []


def _original_exited(pid: int, birth: str) -> bool:
    try:
        return process_exit.observe_original_exit(pid, birth)
    except (OSError, ValueError, NotImplementedError):
        return False


class HistoryRefreshPending(DaemonDrainingError):
    """Retryable: attaching waits for the session's inherited history to install."""

    def __init__(self, session_id: str) -> None:
        self.what = "attachment"
        Exception.__init__(self, f"session {session_id} history is merging from the previous bridge; retry shortly")


def refuse_attach_while_refreshing(session: Session) -> None:
    """A retained Host's history is retired until readers detach and its replacement installs."""
    log_ = session.event_log
    if session.awaiting_maintenance_refresh and log_ is not None and log_.source_refreshing:
        raise HistoryRefreshPending(session.session_id)


def _stop_blocked_restart(manager: SessionManager, session: Session) -> None:
    """Apply a cold start's restart boundary to a session whose stop intent or custody blocked Host settlement.

    The previous frontend exited without completing that stop, so no process of
    this generation runs the session; a cold start would mark it STOPPED.
    """
    row = manager.db.get_session(session.session_id)
    if (row is None or session.event_log is None or row["status"] not in restart_stop.ACTIVE
            or (row["cold_recovery_stop_token"] is None and row["runtime_custody_json"] is None)):
        return
    interrupted = restart_stop.stop_after_restart(manager.db, session, time.time())
    restart_stop.publish_restart_stop(session.event_log, interrupted)


def awaiting_refresh(manager: SessionManager) -> bool:
    return any(session.awaiting_maintenance_refresh for session in manager.list_sessions())


async def refresh_when_owned(manager: SessionManager, root: Path, port: int | None) -> None:
    """Refresh inherited snapshots only after the route flip and predecessor exit."""
    if not awaiting_refresh(manager):
        return
    def route() -> bool:
        return owns_session_maintenance(root, port)
    if await asyncio.to_thread(route):
        await refresh_inherited_sessions(manager, route)


def owns_session_maintenance(root: Path, port: int | None) -> bool:
    """This frontend is the active route and any previous frontend has exited."""
    try:
        table = routing.read_table(root, strict=True)
        if not table:
            return False
        raw = table.get("active")
        active = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
        pid = os.getpid()
        if (
            active is None or active.pid != pid or active.port != port
            or not active.process_start_time or active.process_start_time != process_start_time(pid)
        ):
            return False
        if "previous" not in table:
            return True
        raw = table["previous"]
        previous = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
        if previous is None or previous.pid is None or not previous.process_start_time:
            return False
        return bool(process_exit.observe_original_exit(previous.pid, previous.process_start_time))
    except (OSError, ValueError, NotImplementedError):
        return False
