"""Explicit local enrollment and retained handoff; never a legacy downgrade."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
import asyncio
import ipaddress
import time

from fastapi import APIRouter, HTTPException, Query, Request

from ..db import Database
from .. import compatible_inbox, delivery_telemetry
from ..db_live_message_receipts import MAX_RECOVERY_MESSAGE_ID
from ..inbox_custody import InboxConsumer
from ..live_inbox_models import (
    InboxBeginResult, InboxBindingInfo, InboxEnrollRequest, InboxHandoffRequest, InboxPollRequest,
    InboxNegotiateRequest, InboxNegotiationInfo, InboxOutcomeRequest, InboxOutcomeResult,
    InboxPollResult, InboxHandoffReceipt, InboxRecoveryResult, RetainedInboxMessage,
    InboxDispositionRequest,
    InboxCurrentRequest,
)
from ..live_inbox_runtime import LiveInboxRuntime
from ..live_message_models import SendMessageRequest
from ..loop_governance import LoopGovernance
from ..runtime_custody import RuntimeCustodyError

router = APIRouter(
    prefix="/api/v1/live-sessions/{session_id}/retained-inbox", tags=["live-sessions"],
)


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _local_database(request: Request, *, write: bool = True) -> Database:
    # Shared-token middleware remains mandatory. Loopback alone is not a user
    # ACL; this additionally refuses unsupported network/proxy ingress.
    config = getattr(request.app.state, "config", None)
    bind = getattr(config, "bind", "")
    peer = request.client
    if (
        not (bind == "localhost" or _is_loopback(bind))
        or peer is None or not _is_loopback(peer.host)
        or any(key == "forwarded" or key.startswith("x-forwarded-")
               for key in request.headers)
    ):
        raise HTTPException(status_code=409, detail={
            "code": "retained_inbox_ingress_unsupported",
            "message": "Retained inbox requires the admitted local endpoint; proxy ingress is unqualified",
        })
    db = getattr(request.app.state, "db", None)
    if not isinstance(db, Database):
        raise HTTPException(status_code=503, detail="database not ready")
    if write and db.read_only:
        raise HTTPException(status_code=503, detail="retained inbox database is read-only")
    return db


@router.get("/recovery", response_model=InboxRecoveryResult)
def recover_handoffs(
    session_id: str, request: Request,
    limit: int = Query(default=50, ge=1, le=100),
    after: int = Query(default=0, ge=0, le=MAX_RECOVERY_MESSAGE_ID),
) -> InboxRecoveryResult:
    """Read pending original observations without enrollment or admission."""
    db = _local_database(request, write=False)
    with _refusals():
        rows = db.inspect_live_handoff_recovery(session_id, limit=limit, after=after)
    return InboxRecoveryResult.model_validate(rows)


@router.get("/recovery/{message_id}", response_model=InboxHandoffReceipt)
def recover_handoff(
    session_id: str, message_id: int, request: Request,
) -> InboxHandoffReceipt:
    """Observe an original attempt, including a consumed outcome after reply loss."""
    db = _local_database(request, write=False)
    with _refusals():
        row = db.live_message_handoff_receipt(session_id, message_id)
    if row is None:
        raise HTTPException(status_code=404, detail="original inbox handoff is unavailable")
    return InboxHandoffReceipt.model_validate(row)


def _serving_database(request: Request) -> Database:
    db = _local_database(request)
    manager = getattr(request.app.state, "session_manager", None)
    if (
        not getattr(request.app.state, "ready", False)
        or getattr(request.app.state, "shutting_down", False)
        or (manager is not None and manager.is_draining)
    ):
        raise HTTPException(status_code=503, detail="retained inbox frontend is not serving")
    return db


def _current_owners(request: Request) -> tuple[Database, LoopGovernance, LiveInboxRuntime]:
    db = _serving_database(request)
    governance = getattr(request.app.state, "loop_governance", None)
    runtime = getattr(request.app.state, "live_inbox_runtime", None)
    if not isinstance(governance, LoopGovernance) or not isinstance(runtime, LiveInboxRuntime):
        raise HTTPException(status_code=503, detail="retained inbox owners are unavailable")
    return db, governance, runtime


def _consumer(session_id: str, body: InboxNegotiateRequest) -> InboxConsumer:
    consumer = body.consumer.observation()
    if consumer.session_id != session_id:
        raise RuntimeCustodyError("Retained inbox requires the exact native session id")
    return consumer


def _native_receiving(request: Request, body: InboxNegotiateRequest) -> bool:
    """Select the adapter; automatic requests still require a stored native venue."""
    if body.receiving_api == "native-sdk-v1":
        return True
    governance = getattr(request.app.state, "loop_governance", None)
    return (
        body.consumer.portable_launch is None
        and isinstance(governance, LoopGovernance)
        and governance.unconfigured_legacy()
    )


def _compatible_binding(body: InboxCurrentRequest) -> None:
    if body.binding.installation != compatible_inbox.BINDING or body.binding.epoch != 1:
        raise RuntimeCustodyError("Unsupported native SDK inbox binding")


@contextmanager
def _refusals() -> Iterator[None]:
    try:
        yield
    except RuntimeCustodyError as exc:
        raise HTTPException(status_code=409, detail={
            "code": "retained_inbox_refused", "message": str(exc),
        }) from exc


def enqueue_message(
    request: Request, db: Database, session_id: str, body: SendMessageRequest, *,
    kind: str, expected_session_id: str | None, now: float,
) -> tuple[int | None, str | None]:
    """Persist ordinary input before a consumer selects its delivery owner.

    Controls and typed startup keep their separate effect-admission contract.
    Identical keyed recovery retains its original input and receipt.
    """
    if db.read_only:
        raise HTTPException(status_code=503, detail="retained inbox database is read-only")
    compatible = bool(db.execute_read(
        "SELECT 1 FROM bridge_inbox_consumers "
        "WHERE session_id=? AND installation=? AND current=1",
        (session_id, compatible_inbox.BINDING),
    ))
    ordinary = not kind.casefold().startswith(("control:", "startup:"))
    if not ordinary and compatible and _serving_database(request) is not db:
        raise HTTPException(status_code=503, detail="inbox frontend database owner changed")
    admission = None
    refusal = None
    try:
        if ordinary:
            current_db = db
        else:
            current_db = _serving_database(request)
        if current_db is not db:
            raise RuntimeCustodyError("Inbox frontend database owner changed")
        if not ordinary and not compatible:
            _, governance, runtime = _current_owners(request)
            admission = runtime.producer_admission(db, governance)
    except HTTPException as exc:
        detail = exc.detail
        refusal = detail.get("message", str(detail)) if isinstance(detail, dict) else str(detail)
    except RuntimeCustodyError as exc:
        refusal = str(exc)
    from ..live_exact_end_state import (
        live_inbox_custody_guard,
        live_registration_guard,
        raise_if_live_end_fenced,
    )

    result: tuple[int | None, str | None] | None = None
    try:
        for _ in range(3):
            live_row = db.get_live_session(session_id)
            target_sid = str(live_row["session_id"]) if live_row is not None else session_id
            target_wt = (
                str(live_row["worktree_id"])
                if live_row is not None and isinstance(live_row.get("worktree_id"), str) and live_row.get("worktree_id")
                else None
            )
            with live_inbox_custody_guard(target_sid, timeout=5.0):
                with live_registration_guard(target_sid, target_wt, timeout=5.0):
                    recheck = db.get_live_session(session_id)
                    recheck_sid = str(recheck["session_id"]) if recheck is not None else session_id
                    if recheck_sid != target_sid:
                        # Same-process rollover changed canonical target between lookup and lock:
                        # retry under the new canonical session's custody + registration guards.
                        continue
                    raise_if_live_end_fenced(session_id=target_sid, worktree_id=target_wt)
                    with _refusals():
                        result = db.enqueue_live_message_if_fresh(
                            session_id if body.exact_session else target_sid,
                            sender=body.sender, body=body.body, now=now,
                            reply_to=body.reply_to, kind=kind, delivery=body.delivery,
                            expected_session_id=expected_session_id, idempotency_key=body.idempotency_key,
                            report_duplicate=True, runtime_admission=admission,
                            enrolled_inbox=True, inbox_refusal=refusal,
                            exact_session=body.exact_session,
                            message_version=body.message_version, message_requires=tuple(body.message_requires),
                        )
                    break
    except TimeoutError as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "inbox_busy", "message": "Inbox custody guard is busy; retry shortly"},
        ) from exc
    if result is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "session_rollover_conflict", "message": "Session rolled over repeatedly during enqueue"},
        )
    message_id, reason = result
    if message_id is not None and reason is None:
        delivery_telemetry.committed(db, session_id, message_id, "admitted")
    return result


@router.post("/negotiate", response_model=InboxNegotiationInfo)
def negotiate(
    session_id: str, body: InboxNegotiateRequest, request: Request,
) -> InboxNegotiationInfo:
    if _native_receiving(request, body):
        db = _serving_database(request)
        with _refusals():
            predecessor = compatible_inbox.negotiate(
                db, _consumer(session_id, body), now=time.time(),
                native_only=body.receiving_api is None,
            )
        return InboxNegotiationInfo(
            binding=InboxBindingInfo(installation=compatible_inbox.BINDING, epoch=1),
            expected_incarnation=predecessor,
        )
    db, governance, runtime = _current_owners(request)
    with _refusals():
        observation = runtime.negotiate(
            db, governance, _consumer(session_id, body), now=time.time(),
        )
    return InboxNegotiationInfo(**asdict(observation))


@router.post("/enroll", response_model=InboxNegotiationInfo)
def enroll(
    session_id: str, body: InboxEnrollRequest, request: Request,
) -> InboxNegotiationInfo:
    if _native_receiving(request, body):
        db = _serving_database(request)
        with _refusals():
            _compatible_binding(body)
            compatible_inbox.enroll(
                db, _consumer(session_id, body),
                expected_incarnation=body.expected_incarnation, now=time.time(),
                native_only=body.receiving_api is None,
            )
        return InboxNegotiationInfo(
            binding=body.binding, expected_incarnation=body.expected_incarnation,
        )
    db, governance, runtime = _current_owners(request)
    with _refusals():
        runtime.enroll(
            db, governance, _consumer(session_id, body), body.binding.observation(),
            expected_incarnation=body.expected_incarnation, now=time.time(),
        )
    return InboxNegotiationInfo(
        binding=body.binding, expected_incarnation=body.expected_incarnation,
    )


@router.post("/poll", response_model=InboxPollResult)
async def poll(session_id: str, body: InboxPollRequest, request: Request) -> InboxPollResult:
    from .live_startup_controls import startup_readiness
    from ..live_exact_end_state import live_end_fence_active, live_inbox_custody_guard
    from ..message_contracts import project_offer

    def _run_poll() -> tuple[InboxPollResult, bool]:
        with live_inbox_custody_guard(session_id):
            if live_end_fence_active(session_id):
                return (
                    InboxPollResult(binding=body.binding, consumer=body.consumer, messages=[]),
                    False,
                )
            if _native_receiving(request, body):
                db = _serving_database(request)
                with _refusals():
                    _compatible_binding(body)
                    rows = compatible_inbox.poll(
                        db, _consumer(session_id, body), now=time.time(), limit=body.limit,
                        native_only=body.receiving_api is None, reattempt=body.reattempt,
                    )
            else:
                db, governance, runtime = _current_owners(request)
                with _refusals():
                    rows = runtime.poll(
                        db, governance, _consumer(session_id, body), body.binding.observation(),
                        now=time.time(), limit=body.limit,
                    )
            readiness_pending = (
                compatible_inbox.session_has_pending_readiness_controls(db, session_id)
                if body.wait_ms is not None
                else False
            )
            result = InboxPollResult(
                binding=body.binding, consumer=body.consumer,
                messages=[RetainedInboxMessage.model_validate(project_offer({
                    **row, "plugin_readiness": startup_readiness(db, session_id, str(row["kind"])),
                })) for row in rows],
                readiness_controls_pending=readiness_pending if body.wait_ms is not None else None,
            )
            return result, readiness_pending

    db_hint = getattr(request.app.state, "db", None)
    wakeup = getattr(db_hint, "live_inbox_wakeup", None)
    wake_seq = wakeup.snapshot(session_id) if wakeup is not None else -1
    result, readiness_pending = await asyncio.to_thread(_run_poll)
    if (
        not result.messages
        and not readiness_pending
        and body.wait_ms
        and wakeup is not None
        and not getattr(request.app.state, "shutting_down", False)
        and not live_end_fence_active(session_id)
    ):
        await wakeup.wait(session_id, since=wake_seq, timeout=body.wait_ms / 1000.0)
        mgr = getattr(request.app.state, "session_manager", None)
        if (
            not getattr(request.app.state, "shutting_down", False)
            and getattr(request.app.state, "ready", False)
            and not (mgr is not None and mgr.is_draining)
        ):
            result, _ = await asyncio.to_thread(_run_poll)
    return result


@router.post("/begin", response_model=InboxBeginResult)
def begin(session_id: str, body: InboxHandoffRequest, request: Request) -> InboxBeginResult:
    from ..live_exact_end_state import live_end_fence_active, live_inbox_custody_guard

    with live_inbox_custody_guard(session_id):
        if live_end_fence_active(session_id):
            return InboxBeginResult(begin=False)
        if _native_receiving(request, body):
            db = _serving_database(request)
            with _refusals():
                _compatible_binding(body)
                granted = compatible_inbox.begin(
                    db, _consumer(session_id, body), body.message_id, body.handoff_id, now=time.time(),
                    native_only=body.receiving_api is None, attempt=body.attempt,
                )
            if granted:
                delivery_telemetry.committed(db, session_id, body.message_id, "handoff_started")
            return InboxBeginResult(begin=granted)
        db, governance, runtime = _current_owners(request)
        with _refusals():
            granted = runtime.begin(
                db, governance, _consumer(session_id, body), body.binding.observation(),
                body.message_id, body.handoff_id, now=time.time(),
            )
        if granted:
            delivery_telemetry.committed(db, session_id, body.message_id, "handoff_started")
        return InboxBeginResult(begin=granted)


@router.post("/disposition")
def disposition(
    session_id: str, body: InboxDispositionRequest, request: Request,
) -> dict[str, object]:
    """Record the current receiver's disposition on the original message."""
    from ..live_exact_end_state import live_inbox_custody_guard, raise_if_live_end_fenced
    from ..message_contracts import dispose

    guard_cm = live_inbox_custody_guard(session_id) if body.state == "started" else nullcontext()
    with guard_cm:
        if body.state == "started":
            raise_if_live_end_fenced(session_id=session_id)
        with _refusals():
            consumer = _consumer(session_id, body)
            now = time.time()
            if _native_receiving(request, body):
                db = _serving_database(request)
                _compatible_binding(body)
                with db._runtime_transaction(write=True) as conn:
                    compatible_inbox.require_live(
                        conn, session_id, now, native_only=body.receiving_api is None,
                    )
                    compatible_inbox.require_current(conn, consumer)
                    if body.state == "started":
                        original = conn.execute(
                            "SELECT * FROM live_messages WHERE id=? AND session_id=?",
                            (body.message_id, session_id),
                        ).fetchone()
                        if original is None:
                            raise RuntimeCustodyError("Original message is unavailable")
                        if original["kind"] in ("control:set-mode", "control:set-mode-ready"):
                            compatible_inbox.require_control_admission(db, conn, original)
                    return dispose(
                        conn, consumer, body.message_id, body.state, body.code, body.reason, now=now,
                    )
            db, governance, runtime = _current_owners(request)
            installation, admission = runtime._context(db, governance, binding=body.binding.observation())
            with db._runtime_transaction(write=True) as conn:
                identity = db._runtime_installation(installation)
                db._inbox_admission(conn, identity, admission)
                db._current_inbox_consumer(conn, consumer, now, identity, admission.epoch)
                return dispose(
                    conn, consumer, body.message_id, body.state, body.code, body.reason, now=now,
                )


@router.post("/outcome", response_model=InboxOutcomeResult)
def outcome(
    session_id: str, body: InboxOutcomeRequest, request: Request,
) -> InboxOutcomeResult:
    # Original observations can settle after closure, deregistration or retire.
    # No current binding or fresh admission is acquired by reporting an outcome.
    db = _local_database(request)
    with _refusals():
        stage = db.record_live_message_handoff(
            _consumer(session_id, body), body.message_id, body.handoff_id,
            outcome=body.outcome, now=time.time(),
            compatible_consumer=body.receiving_api == "native-sdk-v1",
        )
    delivery_telemetry.committed(db, session_id, body.message_id, stage)
    return InboxOutcomeResult.model_validate({"stage": stage})
