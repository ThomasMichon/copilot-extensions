"""Optional startup projections, independent of receipt admission and reattachment."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

from agent_bridge.events import EventLog
from agent_bridge.session_host.index_writer import held_wait

from .dormant_progress import _progress_page
from .store_identity import verify_open_store

if TYPE_CHECKING:
    from agent_bridge.db import Database

    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord

_PAGE_TIMEOUT = .25
_T = TypeVar("_T")
_Stamp = tuple[float, str, str | None, int]


def _stamp(facade: CoreV2SessionFacade, record: CoreV2SessionRecord) -> _Stamp:
    return record.created_at, record.venue_id, record.launch_id, facade._stop_seqs().get(record.session_id, 0)


def _committed_head(db: Database, sid: str) -> int | None:
    if verify_open_store(db.owner_database_identity, db.db_path) is None:
        return None
    return int(db.execute_read("SELECT MAX(event_id) FROM events WHERE session_id=?", (sid,))[0][0] or 0)


def _cached_page(
    log: EventLog, after: int, through: int,
) -> tuple[str | None, int, int, dict[str, str]]:
    from agent_bridge.session_manager import _parse_progress_markers

    continuity, floor, _head, rows = log.snapshot_window_with_floor(after=after, limit=128)
    progress: dict[str, str] = {}
    for event in rows:
        if event.id > through:
            break
        after = event.id
        if event.event == "agent_message" and event.data.get("history_replay") is not True:
            progress.update(_parse_progress_markers(str(event.data.get("text", ""))))
    return continuity, floor, after, progress


def _diagnostic_log(db: Database | None, record: CoreV2SessionRecord) -> EventLog | None:
    sid = record.session_id
    if db is None:
        return EventLog()
    if db.get_session(sid) is None:
        return None
    target = record.metadata.get("target")
    worktree = target.get("worktree_id") if isinstance(target, dict) else None
    return EventLog.from_db(
        db, sid, acp_session_id=record.acp_session_id,
        worktree_id=worktree if isinstance(worktree, str) else None,
    )


def schedule_startup_history(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, *,
    restore_progress: bool = True, unknown: list[tuple[int, str | None]] | None = None,
) -> None:
    """Project bounded pages in the background without holding the turn lock or reattach lease."""
    if facade._closed or (not restore_progress and not unknown):
        return
    sid, stamp = record.session_id, _stamp(facade, record)
    tasks: dict[str, tuple[_Stamp, asyncio.Task[None]]] = facade.__dict__.setdefault("_startup_history_tasks", {})
    if prior := tasks.get(sid):
        if prior[0] == stamp:
            return
        prior[1].cancel()
    slots: asyncio.Semaphore = facade.__dict__.setdefault("_dormant_progress_slots", asyncio.Semaphore(2))
    db = facade._legacy_db()

    def current() -> CoreV2SessionRecord | None:
        latest = facade._registry.get(sid)
        if facade._closed or latest is None or _stamp(facade, latest) != stamp or facade._is_stopping(sid):
            return None
        return latest

    async def read(call: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
        return await asyncio.wait_for(facade._engine._coordinator._run_store(call, *args, **kwargs), _PAGE_TIMEOUT)

    async def project() -> None:
        markers: dict[str, str] = {}
        cached = facade._event_logs.get(sid)
        if cached is not None:
            epoch, floor, head, _ = await read(cached.snapshot_window_with_floor, after=0, limit=0)
            after = max(0, floor - 1)
            while after < head and current() is not None:
                page_epoch, page_floor, nxt, page = await read(_cached_page, cached, after, head)
                if page_epoch != epoch or page_floor > after + 1 or nxt <= after:
                    return
                after = nxt
                markers.update(page)
            if facade._event_logs.get(sid) is not cached or await read(lambda: cached.continuity_id) != epoch:
                return
        elif db is not None:
            committed_head = await read(_committed_head, db, sid)
            if committed_head is None:
                return
            head, after = committed_head, 0
            while after < head and current() is not None:
                after, page = await read(_progress_page, db, sid, after, head)
                markers.update(page)
            if verify_open_store(db.owner_database_identity, db.db_path) is None:
                return
        if (latest := current()) is not None:
            saved = latest.metadata.get("progress")
            facade._progress[sid] = {
                **(saved if isinstance(saved, dict) else {}), **markers, **facade._progress.get(sid, {}),
            }

    async def diagnostics() -> None:
        if not unknown:
            return
        log = facade._event_logs.get(sid) or await read(_diagnostic_log, db, record)
        if log is None or current() is None:
            return
        event_log = facade._event_logs.setdefault(sid, log)

        def append() -> None:
            with facade._engine._store.end_writer_admission():
                if current() is None:
                    return
                for index, key in unknown:
                    event_log.append("turn_recovery_unknown", {"turn_index": index, "dedup_key": key})

        result, interrupted = await held_wait(append)
        if interrupted:
            raise asyncio.CancelledError
        result.result()

    async def run() -> None:
        async with slots:
            if current() is None:
                return
            if restore_progress:
                try:
                    await project()
                except (asyncio.TimeoutError, OSError, sqlite3.Error):
                    pass
            await diagnostics()

    def done(task: asyncio.Task[None]) -> None:
        if tasks.get(sid) == (stamp, task):
            tasks.pop(sid, None)
        facade._drain_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    task = asyncio.create_task(run())
    tasks[sid] = (stamp, task)
    facade._drain_tasks.add(task)
    task.add_done_callback(done)
