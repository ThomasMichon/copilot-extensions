"""Readiness-bound startup and mode admission for represented sessions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
import time
from typing import Any, Protocol, cast

from fastapi import HTTPException

from ..db import Database
from ..live_controls import SetModeRequest, SetModeResult
from ..live_message_models import SendMessageRequest
from ..plugin_readiness import PluginReadinessError, PluginReadinessRequest, PluginReadinessResult, startup_input_digest
from ..plugin_readiness import READINESS_CONTROL


class ReadinessWaiter(Protocol):
    async def __call__(
        self, db: Database, session_id: str, expectation: PluginReadinessRequest, *,
        operation_key: str | None = None, operation_digest: str | None = None,
    ) -> PluginReadinessResult: ...


def require_original_control_target(db: Database, session_id: str) -> None:
    if db.resolve_live_session_id(session_id) != session_id and db.execute_read(
        "SELECT 1 FROM bridge_inbox_consumers WHERE session_id=? LIMIT 1", (session_id,),
    ):
        raise HTTPException(409, detail={
            "code": "retained_inbox_requires_admission",
            "message": "A retained original cannot transfer control admission through a routing alias",
        })


def startup_readiness(db: Database, session_id: str, kind: str) -> dict[str, Any] | None:
    """Return only the original startup control's selected observation inputs."""
    if not kind.startswith("startup:prompt:"):
        return None
    try:
        control = db.live_control_state(session_id, int(kind.rsplit(":", 1)[1]), include_body=True)
        if control is not None and control.get("kind") == READINESS_CONTROL:
            value = json.loads(control["body"])
            return value if isinstance(value, dict) else None
    except (ValueError, TypeError):
        pass
    return None


def existing_startup_kind(db: Database, key: str, expectation: PluginReadinessRequest) -> str | None:
    rows = db.execute_read("SELECT kind FROM live_messages WHERE idempotency_key=?", (key,))
    if not rows:
        return None
    kind = cast(str, rows[0]["kind"])
    if not kind.startswith("startup:prompt:"):
        raise HTTPException(409, detail="operation was already used without startup readiness")
    try:
        if expectation.expected_session_id is None:
            raise ValueError("startup native session missing")
        control = db.live_control_state(
            expectation.expected_session_id, int(kind.rsplit(":", 1)[1]), include_body=True,
        )
        if control is None:
            raise ValueError("startup receipt missing")
        original = json.loads(control["body"])
        original.pop("selection_digest", None)
        previous = PluginReadinessRequest.model_validate(original)
    except (ValueError, TypeError, KeyError):
        raise HTTPException(409, detail="operation readiness receipt is unavailable") from None
    def selection(value: PluginReadinessRequest) -> dict[str, Any]:
        data = value.model_dump(exclude={"timeout_seconds", "expected_session_id"})
        data["plugins"] = sorted(data["plugins"], key=lambda item: item["projected_source"])
        return data
    if selection(previous) != selection(expectation):
        raise HTTPException(409, detail="operation compiled plugin selection changed")
    return kind


async def startup_message(
    db: Database, body: SendMessageRequest, target: dict[str, Any] | None, session_id: str, *,
    existing_kind: Callable[[Database, str, PluginReadinessRequest], str | None],
    wait_readiness: ReadinessWaiter,
) -> tuple[str, str]:
    require_original_control_target(db, session_id)
    if body.kind != "prompt" or body.delivery != "queue" or not body.idempotency_key:
        raise HTTPException(400, detail="owned startup requires a queued prompt and operation key")
    if target is None:
        raise HTTPException(404, detail="live session not found")
    target_session_id = cast(str, target["session_id"])
    assert body.plugin_readiness is not None
    expectation = body.plugin_readiness.model_copy(update={"expected_session_id": target_session_id})
    if body.plugin_readiness.expected_session_id not in (None, target_session_id):
        raise HTTPException(409, detail="startup native session changed")
    message_kind = existing_kind(db, body.idempotency_key, expectation)
    if message_kind is None:
        try:
            input_digest = startup_input_digest(
                expectation, body=body.body, sender=body.sender, reply_to=body.reply_to,
                delivery=body.delivery,
            )
            observed = await wait_readiness(
                db, session_id, expectation,
                operation_key=body.idempotency_key, operation_digest=input_digest,
            )
        except PluginReadinessError as exc:
            raise HTTPException(409, detail={"code": "plugins_not_ready", "reason": str(exc)}) from exc
        message_kind = existing_kind(db, body.idempotency_key, expectation)
        if message_kind is None:
            message_kind = f"startup:prompt:{observed.control_id}"
    return message_kind, target_session_id


async def set_live_mode(
    db: Database, session_id: str, body: SetModeRequest, *, wait_readiness: ReadinessWaiter,
    poll_seconds: float, claimed_grace_seconds: float, mode_control: str, ready_mode_control: str,
) -> SetModeResult:
    require_original_control_target(db, session_id)
    expected_mode_session = body.expected_session_id
    control_kind = mode_control
    control_body: str = body.mode
    if body.plugin_readiness is not None:
        try:
            observed = await wait_readiness(db, session_id, body.plugin_readiness)
        except PluginReadinessError as exc:
            raise HTTPException(409, detail={"code": "plugins_not_ready", "reason": str(exc)}) from exc
        if expected_mode_session is not None and expected_mode_session != observed.session_id:
            raise HTTPException(409, detail="mode/readiness native session mismatch")
        expected_mode_session = observed.session_id
        control_kind = ready_mode_control
        control_body = json.dumps({
            "mode": body.mode,
            "plugin_readiness": {
                **body.plugin_readiness.model_dump(),
                "expected_session_id": observed.session_id,
                "selection_digest": observed.selection_digest,
            },
        })
    from ..live_exact_end_state import (
        live_inbox_custody_guard,
        live_registration_guard,
        raise_if_live_end_fenced,
    )

    def _enqueue_mode_control() -> tuple[str, int | None, str | None]:
        for _ in range(3):
            target = db.get_live_session(session_id)
            target_sid = str(target["session_id"]) if target is not None else session_id
            target_wt = (
                str(target["worktree_id"])
                if target is not None and isinstance(target.get("worktree_id"), str) and target.get("worktree_id")
                else None
            )
            with live_inbox_custody_guard(target_sid, timeout=5.0):
                with live_registration_guard(target_sid, target_wt, timeout=5.0):
                    recheck = db.get_live_session(session_id)
                    recheck_sid = str(recheck["session_id"]) if recheck is not None else session_id
                    if recheck_sid != target_sid:
                        continue
                    raise_if_live_end_fenced(session_id=target_sid, worktree_id=target_wt)
                    cid, rsn = db.enqueue_live_message_if_fresh(
                        session_id,
                        sender=body.sender,
                        body=control_body,
                        now=time.time(),
                        kind=control_kind,
                        delivery="queue",
                        expected_session_id=expected_mode_session,
                        enrolled_inbox=True,
                    )
                    return target_sid, cid, rsn
        raise HTTPException(
            status_code=409,
            detail={"code": "session_rollover_conflict", "message": "Session rolled over repeatedly during mode change"},
        )

    try:
        target_session_id, control_id, reason = await asyncio.to_thread(_enqueue_mode_control)
    except TimeoutError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "inbox_busy", "message": "Inbox custody guard is busy; retry shortly"},
        ) from exc
    if reason == "not_found":
        raise HTTPException(status_code=404, detail="live session not found")
    if reason is not None or control_id is None:
        raise HTTPException(
            status_code=409,
            detail=f"live session {session_id} can't take a mode change now ({reason})",
        )
    def settled() -> SetModeResult | None:
        # Follow a session-id change while waiting: the control moves with it.
        # (the DB reads and writes resolve the alias in-statement).
        nonlocal target_session_id
        outcome = (db.live_control_state(target_session_id, control_id) or {}).get("outcome")
        target_session_id = db.resolve_live_session_id(target_session_id)
        if outcome == "applied":
            return SetModeResult(session_id=target_session_id, mode=body.mode, applied=True, state="applied")
        if outcome == "unknown":
            return SetModeResult(
                session_id=target_session_id, mode=body.mode, applied=None, state="in_flight",
                detail="the session reported an unknown outcome; the original change may already have applied",
            )
        if outcome is not None:
            return SetModeResult(
                session_id=target_session_id, mode=body.mode, applied=False, state="rejected",
                detail="the session couldn't apply it",
            )
        return None

    deadline = time.monotonic() + body.wait_timeout
    while time.monotonic() < deadline:
        if (result := settled()) is not None:
            return result
        await asyncio.sleep(poll_seconds)
    withdrawn = db.withdraw_live_control(target_session_id, control_id, time.time())
    target_session_id = db.resolve_live_session_id(target_session_id)
    if withdrawn:
        return SetModeResult(
            session_id=target_session_id, mode=body.mode, applied=False, state="withdrawn",
            detail=(
                "the session didn't take it in time: its agent-bridge extension may "
                "predate mode changes, or the session isn't responding"
            ),
        )
    # Claimed: the session is applying it; wait briefly for its outcome.
    grace = time.monotonic() + claimed_grace_seconds
    while True:
        if (result := settled()) is not None:
            return result
        if time.monotonic() >= grace:
            break
        await asyncio.sleep(poll_seconds)
    return SetModeResult(
        session_id=target_session_id, mode=body.mode, applied=None, state="in_flight",
        detail="the session took the change but hasn't reported it applied; it may still apply",
    )
