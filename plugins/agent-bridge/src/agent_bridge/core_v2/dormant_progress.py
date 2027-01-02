"""Reconcile dormant progress from bounded pages of committed history."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

from .store_identity import verify_open_store

if TYPE_CHECKING:
    from agent_bridge.db import Database

    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord


def _progress_page(db: Database, sid: str, after: int, head: int) -> tuple[int, dict[str, str]]:
    from agent_bridge.session_manager import _parse_progress_markers

    progress: dict[str, str] = {}
    rows = db.execute_read(
        "SELECT event_id,event_type,data_json FROM events "
        "WHERE session_id=? AND event_id>? AND event_id<=? ORDER BY event_id LIMIT 128",
        (sid, after, head),
    )
    for row in rows:
        if row["event_type"] == "agent_message":
            data = json.loads(row["data_json"])
            if isinstance(data, dict) and data.get("history_replay") is not True:
                progress.update(_parse_progress_markers(str(data.get("text", ""))))
    return int(rows[-1]["event_id"]) if rows else head, progress


def schedule_dormant_progress(facade: CoreV2SessionFacade, record: CoreV2SessionRecord) -> None:
    from .end_startup import dormant_startup_session

    sid = record.session_id
    db = facade._legacy_db()
    pending: set[str] = facade.__dict__.setdefault("_dormant_progress_pending", set())
    if facade._closed or db is None or sid in pending or sid in facade._progress:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    slots: asyncio.Semaphore = facade.__dict__.setdefault("_dormant_progress_slots", asyncio.Semaphore(2))
    owned_store = getattr(db, "owner_database_identity", None)
    if owned_store is None:
        return
    identity = (record.created_at, record.venue_id, record.launch_id)

    def owned_head() -> int:
        if verify_open_store(owned_store, db.db_path) is None:
            return 0
        rows = db.execute_read("SELECT MAX(event_id) FROM events WHERE session_id=?", (sid,))
        return int(rows[0][0] or 0)

    def current() -> CoreV2SessionRecord | None:
        latest = facade._registry.get(sid)
        if (
            facade._closed or sid in facade._progress or latest is None
            or (latest.created_at, latest.venue_id, latest.launch_id) != identity
            or not dormant_startup_session(latest)
        ):
            return None
        return latest

    async def restore() -> None:
        async with slots:
            worker = facade._engine._coordinator._run_store
            head = await worker(owned_head)
            after = 0
            history: dict[str, str] = {}
            while after < head and current() is not None:
                after, page = await worker(_progress_page, db, sid, after, head)
                history.update(page)
            if (latest := current()) is not None and verify_open_store(owned_store, db.db_path) is not None:
                stored = latest.metadata.get("progress")
                facade._progress[sid] = {**(stored if isinstance(stored, dict) else {}), **history}

    def done(task: asyncio.Task[None]) -> None:
        pending.discard(sid)
        facade._drain_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    pending.add(sid)
    task = loop.create_task(restore())
    facade._drain_tasks.add(task)
    task.add_done_callback(done)
