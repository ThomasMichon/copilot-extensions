"""Immediate live-session shutdown route and shared deregister/termination helper."""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

if TYPE_CHECKING:
    from ..db import Database

router = APIRouter()


class ShutdownLiveSessionRequest(BaseModel):
    """Best-effort shutdown notification emitted on CLI exit or mux pane teardown."""

    pid: int | None = None
    process_started_at: float | None = None
    reason: str = "cli_exit"
    exit_code: int | None = None
    source: str = "extension"
    worktree_id: str | None = None


def _require_finite_start(value: float | None) -> None:
    if value is not None and not math.isfinite(value):
        raise HTTPException(status_code=422, detail="process_started_at must be finite")


def _db(request: Request) -> Database:
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="database not ready")
    return cast("Database", db)


def finish_live_session(
    request: Request,
    session_id: str,
    *,
    pid: int | None = None,
    process_started_at: float | None = None,
    reason: str = "cli_exit",
    exit_code: int | None = None,
    source: str = "extension",
    worktree_id: str | None = None,
) -> dict[str, Any]:
    """Deregister a live session, emit terminal ``session_ended``, and notify federation."""
    _require_finite_start(process_started_at)
    db = _db(request)
    row = db.get_live_session(session_id)
    if row is None and (worktree_id or source == "pane_lifecycle"):
        lookup_handle = worktree_id or session_id
        row = db.resolve_live_session(lookup_handle, now=time.time())
    target_sid = (
        row["session_id"] if isinstance(row, dict) and row.get("session_id") else session_id
    )
    resolved_wt = (
        (row.get("worktree_id") if isinstance(row, dict) else None)
        or worktree_id
    )
    # Only the call that deletes the exact registration drops the represented
    # log and emits terminal session_ended: a late DELETE/shutdown through a
    # retired id (or one that lost a race with a rollover) deletes nothing and
    # must not drop or terminate the live successor's log.
    deleted = db.deregister_live_session(
        target_sid, pid=pid, process_started_at=process_started_at
    )
    ended_seq: int | None = None
    store = getattr(request.app.state, "live_event_store", None)
    if store is not None and deleted:
        ev_log = store.get(target_sid)
        if ev_log is not None:
            end_payload: dict[str, Any] = {"reason": reason, "source": source}
            if exit_code is not None:
                end_payload["exit_code"] = exit_code
            if resolved_wt:
                end_payload["worktree_id"] = resolved_wt
            evt = ev_log.append("session_ended", end_payload)
            ended_seq = evt.id
        for sid in store.ids_of(target_sid) or [target_sid]:
            store.drop(sid)
    if deleted:
        fed_spoke = getattr(request.app.state, "federation_spoke", None)
        notify = getattr(fed_spoke, "notify_live_session_ended", None)
        if callable(notify):
            notify(
                target_sid,
                worktree_id=resolved_wt if isinstance(resolved_wt, str) else None,
                reason=reason,
                exit_code=exit_code,
                source=source,
                seq=ended_seq,
            )
    return {"ok": True, "session_id": target_sid, "ended": bool(deleted)}


@router.post("/{session_id}/shutdown")
async def shutdown_live_session(
    session_id: str,
    request: Request,
    body: ShutdownLiveSessionRequest | None = None,
) -> dict[str, Any]:
    """Explicit immediate shutdown signal from the CLI extension or mux pane teardown."""
    payload = body if body is not None else ShutdownLiveSessionRequest()
    return finish_live_session(
        request,
        session_id,
        pid=payload.pid,
        process_started_at=payload.process_started_at,
        reason=payload.reason,
        exit_code=payload.exit_code,
        source=payload.source,
        worktree_id=payload.worktree_id,
    )
