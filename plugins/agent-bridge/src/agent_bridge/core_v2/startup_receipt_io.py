"""Off-loop reads and bounded durable settlement for startup turn receipts."""

from __future__ import annotations

import asyncio
import contextvars
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from agent_bridge.events import EventLog

from .end_retirement import _read_fence, isolated_registry_writer
from .store_identity import verify_open_store
from .transports import TransportUnavailableError
from .turn_outcomes import release_uncommitted_turn_on, retained_turn_status

if TYPE_CHECKING:
    from agent_bridge.db import Database

    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord


@dataclass(frozen=True)
class ReceiptObservation:
    index: int
    status: str
    created_at: float
    prompt: str
    key: str | None
    change: bool
    outcome: str | None


@dataclass(frozen=True)
class ReceiptPlan:
    turns: list[ReceiptObservation]
    log: EventLog | None
    progress: dict[str, Any] | None


def pending_receipt_committed(db: Database, sid: str, key: str | None) -> bool:
    if not key:
        return False
    if key.startswith("managed-msg:"):
        qid = key.partition(":")[2]
        if not qid.isdigit():
            return False
        rows = db.execute_read(
            "SELECT state FROM managed_message_receipts WHERE session_id=? AND queue_id=?",
            (sid, int(qid)),
        )
        return bool(rows and rows[0]["state"] == "handoff_committed")
    return bool(db.execute_read(
        "SELECT 1 FROM turns WHERE session_id=? AND acquisition_delivery_id=?", (sid, key),
    ))


def _outcome(
    db: Database | None, record: CoreV2SessionRecord, turn: dict[str, Any],
) -> tuple[bool, str | None]:
    retained = retained_turn_status(db, record, turn) if db is not None else None
    if retained is not None:
        return True, retained
    if turn["status"] == "dispatched":
        return True, "unknown_interrupted"
    if turn["status"] == "pending_receipt" and db is not None:
        return True, "admitted" if pending_receipt_committed(db, record.session_id, turn["dedup_key"]) else None
    return False, None


def _read_progress(
    db: Database | None, record: CoreV2SessionRecord, known_log: EventLog | None,
    progress: dict[str, Any], deadline: float,
) -> dict[str, Any] | None:
    from agent_bridge.session_manager import _parse_progress_markers

    from .dormant_progress import _progress_page

    saved = record.metadata.get("progress")
    if isinstance(saved, dict):
        progress.update(saved)
    if known_log is not None:
        for event in known_log.get_events(0):
            if time.monotonic() >= deadline:
                return None
            if event.event == "agent_message" and event.data.get("history_replay") is not True:
                progress.update(_parse_progress_markers(str(event.data.get("text", ""))))
    elif db is not None:
        if verify_open_store(db.owner_database_identity, db.db_path) is None:
            return None
        sid = record.session_id
        rows = db.execute_read("SELECT MAX(event_id) FROM events WHERE session_id=?", (sid,))
        head, after = int(rows[0][0] or 0), 0
        while after < head:
            if time.monotonic() >= deadline:
                return None
            after, page = _progress_page(db, sid, after, head)
            progress.update(page)
        if verify_open_store(db.owner_database_identity, db.db_path) is None:
            return None
    return progress


def _read_plan(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, deadline: float,
    known_log: EventLog | None, progress: dict[str, Any] | None,
) -> ReceiptPlan | None:
    sid, registry, db = record.session_id, facade._registry, facade._legacy_db()
    if time.monotonic() >= deadline or facade._end_assignment_held(sid):
        return None
    turns: list[ReceiptObservation] = []
    for status in ("dispatched", "admitted", "pending_receipt"):
        for turn in registry.list_turns_by_status(sid, status):
            if time.monotonic() >= deadline:
                return None
            needs_change, outcome = _outcome(db, record, turn)
            turns.append(ReceiptObservation(
                turn["turn_index"], status, turn["created_at"], turn["prompt"], turn["dedup_key"],
                needs_change, outcome,
            ))
    projected = _read_progress(db, record, known_log, progress, deadline) if progress is not None else None
    log = known_log
    if log is None and any(turn.outcome == "unknown_interrupted" for turn in turns):
        if db is not None and db.get_session(sid) is not None:
            target = record.metadata.get("target")
            worktree = target.get("worktree_id") if isinstance(target, dict) else None
            log = EventLog.from_db(
                db, sid, acp_session_id=record.acp_session_id,
                worktree_id=worktree if isinstance(worktree, str) else None,
            )
        else:
            log = EventLog()
    return ReceiptPlan(turns, log, projected)


def _apply_receipts(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, plan: ReceiptPlan, admit: Callable[[], bool],
) -> bool:
    sid, registry = record.session_id, facade._registry
    db = facade._legacy_db()
    if facade._end_assignment_held(sid):
        return False
    with ExitStack() as stores:
        if db is not None and any(turn.outcome in (None, "admitted", "unknown_interrupted") for turn in plan.turns):
            if verify_open_store(db.owner_database_identity, db.db_path) is None:
                return False
            # A late legacy receipt must not race a release, replay or unknown result.
            legacy = stores.enter_context(closing(sqlite3.connect(
                db.db_path.absolute().as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=0,
            )))
            legacy.execute("BEGIN IMMEDIATE")
        writer = stores.enter_context(isolated_registry_writer(registry))
        writer.execute("BEGIN IMMEDIATE")
        try:
            with facade._engine._store.end_writer_admission():
                current = writer.execute(
                    "SELECT created_at,venue_id,launch_id FROM v2_sessions WHERE session_id=?", (sid,),
                ).fetchone()
                if (
                    current is None or tuple(current) != (record.created_at, record.venue_id, record.launch_id)
                    or _read_fence(writer, sid) is not None
                    or verify_open_store(registry.owner_store_identity, registry._db_path) is None
                    or (db is not None and verify_open_store(db.owner_database_identity, db.db_path) is None)
                    or not admit()
                ):
                    return False
                count = writer.execute(
                    "SELECT COUNT(*) FROM v2_turns WHERE session_id=? "
                    "AND status IN ('admitted','dispatched','pending_receipt')",
                    (sid,),
                ).fetchone()[0]
                if count != len(plan.turns):
                    return False
                for observed in plan.turns:
                    turn = writer.execute(
                        "SELECT status,created_at,prompt,dedup_key FROM v2_turns WHERE session_id=? AND turn_index=?",
                        (sid, observed.index),
                    ).fetchone()
                    if turn is None or tuple(turn) != (observed.status, observed.created_at, observed.prompt, observed.key):
                        return False
                    if _outcome(db, record, {**dict(turn), "turn_index": observed.index}) != (observed.change, observed.outcome):
                        return False
                    if not observed.change:
                        continue
                    if observed.outcome is None:
                        release_uncommitted_turn_on(writer, sid, observed.index, observed.key)
                    else:
                        registry._write_turn_status(writer, sid, observed.index, observed.outcome)
                writer.commit()
                return True
        finally:
            if writer.in_transaction:
                writer.rollback()


async def apply_before_deadline(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, plan: ReceiptPlan, deadline: float,
) -> tuple[bool, bool]:
    """Withdraw before admission; after admission hold the caller's lease through settlement."""
    gate = threading.Lock()
    admitted = withdrawn = False

    def admit() -> bool:
        nonlocal admitted
        with gate:
            admitted = not withdrawn and time.monotonic() < deadline
            return admitted

    loop = asyncio.get_running_loop()
    def work() -> bool:
        if time.monotonic() >= deadline:
            return False
        return _apply_receipts(facade, record, plan, admit)

    job = loop.run_in_executor(None, contextvars.copy_context().run, work)
    interrupted = False
    try:
        await asyncio.wait({job}, timeout=max(0.0, deadline - time.monotonic()))
    except asyncio.CancelledError:
        interrupted = True
    if not job.done():
        with gate:
            withdrawn = not admitted
        if withdrawn:
            job.add_done_callback(lambda future: future.exception() if not future.cancelled() else None)
            return False, interrupted
    while not job.done():
        try:
            await asyncio.wait({job})
        except asyncio.CancelledError:
            interrupted = True
    try:
        return job.result(), interrupted
    except (OSError, sqlite3.Error, TransportUnavailableError):
        return False, interrupted
    except Exception as exc:
        if interrupted:
            raise asyncio.CancelledError from exc
        raise
