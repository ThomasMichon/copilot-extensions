"""``GET /api/v1/sessions/{session_ref}/attention/current``: the current
attention reason of an owned or a represented session (see
:mod:`agent_bridge.attention_current`). Mounted under the sessions router."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from ..attention_current import (
    CurrentAttention,
    _one_line,
    current_owned_attention,
    current_represented_attention,
)
from ..live_backfill import backfill
from ..models import AttentionReason

router = APIRouter()


def _live_question_attention(
    request: Request,
    row: dict[str, object],
    session_ref: str,
) -> CurrentAttention | None:
    """Fresh live-extension question observation, independent of in-memory history."""
    live_questions = getattr(request.app.state, "live_questions", None)
    if live_questions is None:
        return None
    observed = live_questions.current(str(row["session_id"]), row)
    if observed is None or not observed.requests:
        return None
    latest = observed.requests[-1]
    return CurrentAttention(
        requested_ref=session_ref,
        registry="live",
        session_id=str(row["session_id"]),
        worktree_id=str(row["worktree_id"]) if row.get("worktree_id") is not None else None,
        reason=AttentionReason.INPUT_REQUIRED,
        availability="available",
        fidelity="reduced",
        detail=_one_line(latest.message),
    )


@router.get("/{session_ref}/attention/current", response_model=CurrentAttention)
def get_current_attention(session_ref: str, request: Request) -> CurrentAttention:
    """Owned sessions first (a session id or a worktree handle whose owner
    runs), then the represented session a live registration or worktree head
    names. Never waits."""
    from ..result_snapshot import build_represented_result_snapshot, represented_tail
    from ..live_registration_info import to_info
    from .live_sessions import _db, _resolve_registration, _result_history
    from .sessions import _resolve_result_session

    mgr = request.app.state.session_manager
    try:
        session = _resolve_result_session(mgr, session_ref)
    except HTTPException as exc:
        if exc.status_code != 409:  # 409: the worktree head is a represented session
            raise
        session = None
    if session is not None:
        if session.event_log is None:
            raise HTTPException(
                status_code=409,
                detail="Session history is not loaded in the active bridge generation",
            )
        return current_owned_attention(session, session_ref)
    db = _db(request)
    row = _resolve_registration(db, session_ref)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Session or worktree {session_ref} not found")
    log, _history = _result_history(request, row["session_id"])
    live_question = _live_question_attention(request, row, session_ref)
    if log is None:
        if live_question is not None:
            return live_question
        # A durable registration outlives this generation's in-memory history
        # (a bridge restart): no history is not evidence of no open request.
        return CurrentAttention(
            requested_ref=session_ref, registry="live", session_id=str(row["session_id"]),
            worktree_id=row.get("worktree_id"), availability="unknown_after_restart",
            fidelity="reduced",
        )
    registration = to_info(row).model_dump(mode="json")
    # One captured window for the row and its boundary: a pushed event that lands
    # mid-read can't pair one request's detail with the next one's position.
    tail = represented_tail(log)
    snapshot = build_represented_result_snapshot(
        registration=registration, event_log=log, requested_ref=session_ref, position=None,
        max_items=1, retired_ids=frozenset(db.live_session_aliases_to(row["session_id"])),
        tail=tail,
    )
    current = current_represented_attention(
        snapshot, registration, session_ref,
        tail=tail, replayed_before=backfill(request.app.state).started_at,
    )
    if live_question is not None and current.reason not in (
        AttentionReason.INPUT_REQUIRED,
        AttentionReason.PERMISSION_REQUIRED,
    ):
        return live_question
    return current
