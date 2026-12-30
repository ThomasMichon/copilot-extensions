"""Ordinary prompt admission and pending-queue routes."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response

from .. import anomaly_telemetry
from ..prompt_models import (
    PendingPrompt,
    PendingQueueResponse,
    SubmitPromptRequest,
    SubmitPromptResponse,
)
from ..session_manager import DaemonDrainingError, ProviderTargetRefreshError
from ..session_status import SessionStatus
from ..native_keyed_admission import KeyedNativePrompt, submit as keyed_submit
from ..native_send_admission import NativeSendPrompt, read_receipt, submit as native_send
from ..acquisition_contract import AcquisitionRefused
from ..native_send_settlement import settle as settle_native_send
from ..managed_messages import ManagedMessage

if TYPE_CHECKING:
    from ..native_receipt_records import NativeReceiptRecords
    from ..session_manager import SessionManager

router = APIRouter()


def _managed_reject_http_error(session_id: str, exc: ValueError) -> HTTPException:
    code = str(exc)
    if code in {"session_stopped", "session_stopping"}:
        state = "stopping" if code == "session_stopping" else "stopped"
        return HTTPException(
            409,
            detail={
                "code": code,
                "status": state,
                "requires_resume": True,
                "message": f"Session {session_id} is {state}; resume it before sending",
            },
        )
    return HTTPException(409, detail={"code": code})


@router.get("/{session_id}/messages/receipt")
async def get_managed_message_receipt(
    session_id: str,
    idempotency_key: str,
    request: Request,
    request_digest: str | None = None,
) -> dict[str, Any]:
    """Read an existing durable managed-message receipt without enqueueing new input."""
    from ..managed_messages import lookup_receipt

    manager: SessionManager = request.app.state.session_manager
    try:
        receipt = lookup_receipt(
            manager.db, session_id, idempotency_key, expected_digest=request_digest,
        )
    except ValueError as exc:
        raise _managed_reject_http_error(session_id, exc) from exc
    if receipt is None:
        raise HTTPException(404, detail={"code": "managed_message_receipt_missing"})
    return receipt


@router.post("/{session_id}/messages", status_code=202)
async def accept_managed_message(
    session_id: str, req: ManagedMessage, request: Request, background_tasks: BackgroundTasks,
) -> dict[str, Any]:
    """Accept durable ordinary input without admitting a turn or changing lifecycle."""
    from ..managed_exact_end import end_fence_active
    from ..managed_messages import accept
    from ..queued_resume import is_session_stopping

    manager: SessionManager = request.app.state.session_manager
    owns_v2 = getattr(manager, "owns_core_v2_session", None)
    accept_v2 = getattr(manager, "accept_managed_message", None)
    if callable(owns_v2) and callable(accept_v2) and owns_v2(session_id):
        try:
            return cast("dict[str, Any]", accept_v2(session_id, req, background_tasks))
        except KeyError as exc:
            raise HTTPException(404, detail={"code": "session_not_found"}) from exc
        except ValueError as exc:
            raise _managed_reject_http_error(session_id, exc) from exc
        except sqlite3.Error as exc:
            anomaly_telemetry.emit("send", "send_failed", "write_unconfirmed", kind="error", http_status=503, retryable=True)
            raise HTTPException(503, detail={"code": "managed_message_write_unconfirmed"}) from exc
    session = manager._sessions.get(session_id)
    if isinstance(getattr(manager, "_in_flight_legacy_starts", None), dict):
        from ..core_v2.legacy_inflight import phase_a_input_reject_reason

        if (pre_reject := phase_a_input_reject_reason(cast("Any", manager), session_id)) is not None:
            raise _managed_reject_http_error(session_id, ValueError(pre_reject))

    def _legacy_reject_reason() -> str | None:
        if session is None:
            return None
        if end_fence_active(session):
            return "session_teardown_active"
        if is_session_stopping(session):
            return "session_stopping"
        if session.status == SessionStatus.STOPPED:
            return "session_stopped"
        if session.status == SessionStatus.FAILED:
            return "session_failed"
        return None

    try:
        receipt = accept(
            manager.db,
            session_id,
            req,
            reject_reason=_legacy_reject_reason if session is not None else None,
            allow_starting=(
                session is not None
                and session.status in (SessionStatus.CREATED, SessionStatus.STARTING)
            ),
        )
    except KeyError as exc:
        raise HTTPException(404, detail={"code": "session_not_found"}) from exc
    except ValueError as exc:
        raise _managed_reject_http_error(session_id, exc) from exc
    except sqlite3.Error as exc:
        anomaly_telemetry.emit("send", "send_failed", "write_unconfirmed", kind="error", http_status=503, retryable=True)
        raise HTTPException(503, detail={"code": "managed_message_write_unconfirmed"}) from exc
    if (
        session is not None
        and not receipt["duplicate"]
        and session.status not in (SessionStatus.CREATED, SessionStatus.STARTING)
    ):
        background_tasks.add_task(manager._kick_pending_drain, session, allow_resume=False)
    return receipt


@router.post("/{session_id}/turns/native-bound/send/settle")
async def settle_native_send_route(
    session_id: str, req: NativeSendPrompt, request: Request,
) -> dict[str, Any]:
    """Settle only the original key; never interpret a passive receipt miss as absence."""
    try:
        return await settle_native_send(request.app.state.session_manager, session_id, req)
    except KeyError as exc:
        raise HTTPException(404, detail={"code": "native_session_unavailable"}) from exc
    except DaemonDrainingError as exc:
        raise HTTPException(503, detail={"code": "draining"}) from exc
    except ValueError as exc:
        raise HTTPException(409, detail={"code": str(exc)}) from exc


@router.post("/{session_id}/turns/native-bound/send/receipt")
async def read_native_send(
    session_id: str, req: NativeSendPrompt, request: Request,
) -> dict[str, Any]:
    """Missing historical evidence is unproven, never permission to send."""
    try:
        manager = request.app.state.session_manager
        records: NativeReceiptRecords | None = getattr(request.app.state, "native_receipt_records", None)
        result = (await read_receipt(manager, session_id, req) if records is None or not req.no_resume
                  else await records.reconcile(manager, session_id, req))
    except KeyError as exc:
        raise HTTPException(404, detail={"code": "native_session_unavailable"}) from exc
    except ValueError as exc:
        raise HTTPException(409, detail={"code": str(exc)}) from exc
    if result is None:
        raise HTTPException(404, detail={"code": "native_receipt_missing"})
    return result


@router.post("/{session_id}/turns/native-bound/send")
async def submit_native_send(
    session_id: str, req: NativeSendPrompt, request: Request,
) -> dict[str, Any]:
    """The ordinary send command owns its key and exact retained native target."""
    try:
        manager = request.app.state.session_manager
        records: NativeReceiptRecords | None = getattr(request.app.state, "native_receipt_records", None)
        if records is None or not req.no_resume:
            return await native_send(manager, session_id, req)
        receipt = await records.submit_once(manager, session_id, req)
        if receipt is None:
            raise HTTPException(409, detail={"code": "native_receipt_unproven"})
        return receipt
    except KeyError as exc:
        raise HTTPException(404, detail={"code": "native_session_unavailable"}) from exc
    except DaemonDrainingError as exc:
        anomaly_telemetry.emit("http", "http_503", "draining", kind="error", http_status=503, retryable=True)
        raise HTTPException(503, detail={"code": "draining"}) from exc
    except AcquisitionRefused as exc:
        raise HTTPException(409, detail={"code": exc.code}) from exc
    except ValueError as exc:
        raise HTTPException(409, detail={"code": str(exc)}) from exc


async def _keyed(
    session_id: str, req: KeyedNativePrompt, request: Request, *, read_only: bool,
) -> dict[str, Any]:
    try:
        result = await keyed_submit(
            request.app.state.session_manager, session_id, req, read_only=read_only,
        )
    except KeyError as exc:
        raise HTTPException(404, detail={"code": "native_session_unavailable"}) from exc
    except DaemonDrainingError as exc:
        raise HTTPException(503, detail={"code": "draining"}) from exc
    except AcquisitionRefused as exc:
        raise HTTPException(409, detail={"code": exc.code}) from exc
    except ValueError as exc:
        raise HTTPException(409, detail={"code": str(exc)}) from exc
    if result is None:
        raise HTTPException(404, detail={"code": "native_receipt_missing"})
    return result


@router.post("/{session_id}/turns/native-bound/keyed")
async def submit_keyed_native(
    session_id: str, req: KeyedNativePrompt, request: Request,
) -> dict[str, Any]:
    return await _keyed(session_id, req, request, read_only=False)


@router.post("/{session_id}/turns/native-bound/keyed/receipt")
async def read_keyed_native(
    session_id: str, req: KeyedNativePrompt, request: Request,
) -> dict[str, Any]:
    """Read past admission only; never calls fresh admission on a miss."""
    return await _keyed(session_id, req, request, read_only=True)


@router.post("/{session_id}/turns", response_model=SubmitPromptResponse)
async def submit_prompt(
    session_id: str,
    req: SubmitPromptRequest,
    request: Request,
    response: Response,
) -> SubmitPromptResponse:
    """Submit a prompt to a session.

    ``STOPPED`` and ``STOPPING`` sessions are rejected with HTTP 409
    (``session_stopped:`` / ``session_stopping:``) and require an explicit
    ``POST /resume`` first. ``STARTING`` sessions accept and durably queue
    prompts (HTTP 202, ``queued=true``) for automatic drain on startup settle.
    On ``STARTED`` sessions, ``queue=false`` (default) intentionally retains
    direct-turn semantics (200 ``turn_index`` when idle, 409 when busy), while
    ``queue=true`` durably queues when busy/draining (202, ``queued=true``).
    For unconditional 202 queuing on both ``STARTING`` and ``STARTED`` sessions,
    use ``POST /{session_id}/messages``.
    """
    mgr: SessionManager = request.app.state.session_manager
    try:
        if req.expected_native_session_id is not None and req.queue:
            raise ValueError("native-bound prompts cannot be queued")
        existing_session = mgr.get_session(session_id)
        is_starting = (
            existing_session is not None
            and existing_session.status in (SessionStatus.CREATED, SessionStatus.STARTING)
        )
        if req.queue or (
            is_starting and req.expected_native_session_id is None and not req.no_resume
        ):
            result = await mgr.submit_or_queue_prompt(
                session_id, req.prompt, caller_id=req.caller_id, no_resume=req.no_resume
            )
        else:
            if req.expected_native_session_id is not None or req.no_resume:
                turn_index = await mgr.submit_prompt(
                    session_id, req.prompt, no_resume=req.no_resume,
                    expected_native_session_id=req.expected_native_session_id,
                )
            else:
                turn_index = await mgr.submit_prompt(session_id, req.prompt)
            result = {"queued": False, "turn_index": turn_index}
    except DaemonDrainingError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ProviderTargetRefreshError as exc:
        raise HTTPException(
            status_code=502,
            detail=exc.public_message,
        ) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    effective = result.get("session_id") or session_id  # a successor, after a prompt-triggered handoff
    session = mgr.get_session(effective)
    raw_status = result.get("status")
    status = (
        SessionStatus(raw_status)
        if isinstance(raw_status, str) and raw_status in {s.value for s in SessionStatus}
        else (session.status if session else SessionStatus.IDLE)
    )
    if result.get("queued"):
        response.status_code = 202
        return SubmitPromptResponse(
            status=status, session_id=effective, queued=True,
            queue_id=result.get("queue_id"), position=result.get("position"),
        )
    return SubmitPromptResponse(
        turn_index=result.get("turn_index"), status=status, session_id=effective,
        native_session_id=req.expected_native_session_id,
    )


@router.post("/{session_id}/turns/native-bound", response_model=SubmitPromptResponse)
async def submit_native_bound_prompt(
    session_id: str, req: SubmitPromptRequest, request: Request, response: Response,
) -> SubmitPromptResponse:
    """Conditional ordinary turn admission; older daemons cannot ignore its fence."""
    if not req.expected_native_session_id:
        raise HTTPException(status_code=422, detail="expected_native_session_id is required")
    return await submit_prompt(session_id, req, request, response)


@router.get("/{session_id}/queue", response_model=PendingQueueResponse)
async def get_pending_queue(session_id: str, request: Request) -> PendingQueueResponse:
    """Snapshot a session's durable pending-prompt queue (FIFO order)."""
    mgr: SessionManager = request.app.state.session_manager
    try:
        rows = mgr.list_pending_queue(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    return PendingQueueResponse(
        session_id=session_id,
        pending=[PendingPrompt(**r) for r in rows],
    )


@router.delete("/{session_id}/queue/{queue_id}", status_code=204)
async def remove_pending_prompt(session_id: str, queue_id: int, request: Request) -> None:
    """Drop one queued follow-up by id (operator removes a chip)."""
    mgr: SessionManager = request.app.state.session_manager
    try:
        hit = mgr.remove_pending_prompt(session_id, queue_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    if not hit:
        raise HTTPException(
            status_code=404,
            detail=f"Queued prompt {queue_id} not found for session {session_id}",
        )


@router.delete("/{session_id}/queue", status_code=204)
async def clear_pending_queue(session_id: str, request: Request) -> None:
    """Clear a session's whole durable pending-prompt queue."""
    mgr: SessionManager = request.app.state.session_manager
    try:
        mgr.clear_pending_queue(session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
