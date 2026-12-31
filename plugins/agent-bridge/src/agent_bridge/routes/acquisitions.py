"""Strict session acquisition; legacy create remains unchanged."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from .. import anomaly_telemetry
from ..acquisition_cli import ACQUISITION_PROTOCOL_VERSION
from ..acquisition_contract import AcquisitionRefused, AcquisitionRequest, AcquisitionResult
from ..acquisition_runtime import AcquisitionRuntime
from ..protocol import PLUGIN_READINESS_PROTOCOL_VERSION

router = APIRouter(prefix="/api/v1/acquisitions", tags=["acquisition"])


class RequestEnvelope(AcquisitionRequest):
    protocol_version: int


@router.get("/{delivery_id}")
async def inspect_acquisition(
    delivery_id: str, request: Request, worktree_writer: bool = False,
) -> dict[str, Any]:
    state = request.app.state
    runtime = getattr(state, "acquisition_runtime", None) or AcquisitionRuntime(
        state.session_manager, state.resolver, state.db, state,
    )
    try:
        if worktree_writer:
            return await runtime.inspect_pending(delivery_id, worktree_writer=True)
        return await runtime.inspect_pending(delivery_id)
    except AcquisitionRefused as exc:
        status = 409 if worktree_writer and exc.code != "acquisition_not_found" else 404
        raise HTTPException(status, detail={"code": exc.code, "message": str(exc)}) from exc


@router.post("", response_model=AcquisitionResult)
async def acquire_session(body: RequestEnvelope, request: Request) -> AcquisitionResult:
    if body.protocol_version not in {
        30, 31, 32, ACQUISITION_PROTOCOL_VERSION, PLUGIN_READINESS_PROTOCOL_VERSION,
    } or (
        body.version >= 2 and body.protocol_version < ACQUISITION_PROTOCOL_VERSION
    ) or (
        body.version == 3 and body.protocol_version < PLUGIN_READINESS_PROTOCOL_VERSION
    ) or (
        body.mode == "cli" and body.plugin_readiness is not None
        and body.protocol_version < PLUGIN_READINESS_PROTOCOL_VERSION
    ):
        raise HTTPException(426, detail={
            "code": "unsupported_acquisition_protocol",
            "message": "request does not support strict session acquisition protocol",
            "effect": "not_started",
        })
    state = request.app.state
    if not getattr(state, "ready", True) or state.session_manager.is_draining:
        anomaly_telemetry.emit("acquisition", "acquisition_failed", "acquisition_not_ready", kind="error", http_status=503, retryable=True)
        raise HTTPException(503, detail={"code": "acquisition_not_ready"})
    runtime = getattr(state, "acquisition_runtime", None)
    if runtime is None:
        runtime = state.acquisition_runtime = AcquisitionRuntime(
            state.session_manager, state.resolver, state.db, state,
        )
    req = AcquisitionRequest.model_validate(body.model_dump(exclude={"protocol_version"}))
    try:
        return await runtime.acquire(req)
    except AcquisitionRefused as exc:
        retryable: bool | None = (
            True if exc.code in {"acquisition_draining", "acquisition_pending", "launch_gate_held"}
            else False if exc.code in {"unsupported_acquisition_protocol", "invalid_request"}
            else None
        )
        anomaly_telemetry.emit(
            "acquisition", "acquisition_failed", "acquisition_refused",
            kind="error", http_status=409, retryable=retryable,
        )
        raise HTTPException(409, detail={
            "code": exc.code, "message": str(exc), "delivery_id": req.delivery_id,
            **({"effect": exc.effect} if exc.effect is not None else {}),
        }) from exc
    except sqlite3.IntegrityError as exc:
        if "acquisition launch fence held" not in str(exc):
            raise
        anomaly_telemetry.emit("acquisition", "acquisition_failed", "launch_gate_held", kind="error", http_status=409, retryable=True)
        raise HTTPException(409, detail={"code": "launch_gate_held"}) from exc
    except Exception as exc:
        from ..placement_admission import PlacementAdmissionError

        if isinstance(exc, PlacementAdmissionError):
            raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc
        raise
