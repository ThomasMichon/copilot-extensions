"""Deadline and cancellation ownership for the final exact-end transaction."""

from __future__ import annotations

import asyncio
import contextvars
import sqlite3
import threading
import time
from typing import TYPE_CHECKING

from .end_retirement import commit_end_retirement
from .transports import TransportUnavailableError

if TYPE_CHECKING:
    from .actor_types import SessionSnapshot, SessionSubscriberState
    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord, CoreV2SessionView


def _writer_busy(exc: Exception) -> bool:
    if isinstance(exc, BlockingIOError):
        return True
    if not isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", 0)
    return (code & 255) in (5, 6) or str(exc) in (
        "database is locked", "database table is locked", "retirement store is busy",
    )


async def _retire_in_worker(
    facade: CoreV2SessionFacade, record: CoreV2SessionRecord, *, deadline: float,
    subscribers: SessionSubscriberState | None,
) -> bool:
    from agent_bridge.session_manager import SessionBusyError

    gate = threading.Lock()
    withdrawn = threading.Event()
    admitted = False

    def admit() -> None:
        nonlocal admitted
        with gate:
            if withdrawn.is_set() or time.monotonic() >= deadline:
                raise TimeoutError("session-end-cleanup-deadline")
            if subscribers is not None and subscribers.subscriber_count:
                raise SessionBusyError(record.session_id, ["subscriber"])
            admitted = True

    def write() -> None:
        while not withdrawn.is_set() and (remaining := deadline - time.monotonic()) > 0:
            try:
                commit_end_retirement(facade, record, deadline=deadline, admit=admit)
                return
            except Exception as exc:
                if not _writer_busy(exc):
                    raise
                if admitted:
                    raise TransportUnavailableError("session-end-retirement-writer-busy") from exc
            withdrawn.wait(min(.01, remaining))
        raise TimeoutError("session-end-cleanup-deadline")

    turn_gate = facade._registry.turn_retirement_gate
    acquiring = asyncio.create_task(turn_gate.acquire())
    try:
        await asyncio.wait({acquiring}, timeout=max(0.0, deadline - time.monotonic()))
        if not acquiring.done():
            raise TimeoutError("session-end-cleanup-deadline")
        acquiring.result()
    except BaseException:
        if not acquiring.done():
            acquiring.cancel()
        elif not acquiring.cancelled() and acquiring.exception() is None:
            turn_gate.release()
        raise
    handed_off = False
    try:
        # A cancelled caller must not cancel the future wrapping a running thread.
        loop = asyncio.get_running_loop()
        worker = loop.run_in_executor(None, contextvars.copy_context().run, write)
        interrupted = False
        try:
            await asyncio.wait({worker}, timeout=max(0.0, deadline - time.monotonic()))
        except asyncio.CancelledError:
            interrupted = True
        if not worker.done():
            with gate:
                if not admitted:
                    withdrawn.set()
            if withdrawn.is_set():
                def release_after_withdrawal(outcome: asyncio.Future[None]) -> None:
                    turn_gate.release()
                    if not outcome.cancelled():
                        outcome.exception()

                handed_off = True
                worker.add_done_callback(release_after_withdrawal)
                if interrupted:
                    raise asyncio.CancelledError
                raise TimeoutError("session-end-cleanup-deadline")
        while not worker.done():
            try:
                await asyncio.wait({worker})
            except asyncio.CancelledError:
                interrupted = True
        try:
            worker.result()
        except Exception as exc:
            if interrupted:
                raise asyncio.CancelledError from exc
            raise
        return interrupted
    finally:
        if not handed_off:
            turn_gate.release()


async def remove_ended_session(
    facade: CoreV2SessionFacade, sid: str, snap: SessionSnapshot, *,
    deadline: float, check_subscribers: bool,
) -> tuple[CoreV2SessionView, bool]:
    from agent_bridge.session_status import SessionStatus

    facade._cancel_queued_resume(sid)
    record = facade._require_record(sid)
    final_view = facade._view_from_record(record, snapshot=snap)
    final_view.status = SessionStatus.ENDED
    subscribers = facade._subscriber_state_for(sid) if check_subscribers else None
    interrupted = await _retire_in_worker(facade, record, deadline=deadline, subscribers=subscribers)
    forget_ended_session(facade, sid)
    return final_view, interrupted


def forget_ended_session(facade: CoreV2SessionFacade, sid: str) -> None:
    facade._cancel_queued_resume(sid)
    facade._engine.unregister_session(sid)
    facade._transports.pop(sid, None)
    facade._retire_event_log(sid)
    facade._pop_subscriber_state(sid)
    facade._permission_callbacks.pop(sid, None)
    facade._progress.pop(sid, None)
    facade._usage_cache.pop(sid, None)
    facade._last_output_at.pop(sid, None)
    facade._pending_meta_patches.pop(sid, None)
    facade._crossed_thresholds.pop(sid, None)
    facade._adopted_hosts.discard(sid)
    facade._reattach_pending.discard(sid)
