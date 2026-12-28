"""Stopped-session resume and retained-recovery HTTP adapters."""

from __future__ import annotations

import asyncio
from typing import Any
from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse

from agent_remote_driver.session_preferences import PreferenceApplicationError

from ..acquisition_contract import AcquisitionRefused
from ..models import ResumeSessionRequest, SessionInfo
from ..session_manager import (
    DaemonDrainingError,
    ProviderTargetRefreshError,
    SessionManager,
)
from .retained_metadata import router as metadata_router

router = APIRouter()
router.include_router(metadata_router)


@router.post("/{session_id}/resume", response_model=SessionInfo)
async def resume_session(
    session_id: str, request: Request, body: ResumeSessionRequest | None = Body(default=None),
) -> SessionInfo | JSONResponse:
    """Resume a stopped session by spawning a new agent process."""
    from .sessions import _session_info

    mgr: SessionManager = request.app.state.session_manager
    try:
        if body and body.retained_recovery is not None:
            from ..retained_session_recovery import resume

            session, recovery = await resume(
                mgr, session_id, body.retained_recovery, body.worktree_writer,
                lambda: bool(getattr(request.app.state, "ready", False)),
            )
            return JSONResponse({
                **_session_info(session, mgr).model_dump(mode="json"), "retained_recovery": recovery,
            })
        resume_kwargs: dict[str, Any] = {}
        if body and body.worktree_writer:
            resume_kwargs["worktree_writer"] = body.worktree_writer
        if body and body.model is not None:
            resume_kwargs["model"] = body.model
        if body and body.effort is not None:
            resume_kwargs["effort"] = body.effort
        session = await mgr.resume_session(session_id, **resume_kwargs)
    except (AcquisitionRefused, PreferenceApplicationError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except DaemonDrainingError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    except ValueError as exc:
        detail = exc.detail() if hasattr(exc, "detail") and callable(exc.detail) else str(exc)
        raise HTTPException(status_code=409, detail=detail) from exc
    except ProviderTargetRefreshError as exc:
        raise HTTPException(
            status_code=502,
            detail=exc.public_message,
        ) from exc
    except (ConnectionError, TimeoutError, asyncio.TimeoutError, RuntimeError) as exc:
        from ..acp_diagnostics import connection_error_detail, unwrap_resume_error
        from ..resume_preferences import unwrap_preference_error

        pref_exc = unwrap_preference_error(exc)
        if pref_exc is not None:
            raise HTTPException(status_code=409, detail=str(pref_exc)) from exc
        unwrapped = unwrap_resume_error(exc)
        if isinstance(unwrapped, ConnectionError):
            raise HTTPException(status_code=502, detail=connection_error_detail(unwrapped)) from exc
        if isinstance(unwrapped, (TimeoutError, asyncio.TimeoutError)):
            raise HTTPException(
                status_code=504,
                detail={"reason": "acp_resume_timeout", "detail": str(exc) or "ACP resume timed out"},
            ) from exc
        raise HTTPException(status_code=500, detail=str(exc))

    info = _session_info(session, mgr)
    if getattr(session, "resume_queued", False):
        return JSONResponse(
            status_code=202,
            content={**info.model_dump(mode="json"), "stopping": True, "resume_queued": True},
        )
    return info


@router.get("/{session_id}/retained-recovery/{operation_id:path}")
async def inspect_retained_recovery(session_id: str, operation_id: str, request: Request) -> dict[str, Any]:
    from ..retained_recovery_settlement import inspect

    try:
        return await inspect(
            request.app.state.session_manager, session_id, operation_id,
            lambda: bool(getattr(request.app.state, "ready", False)),
        )
    except (AcquisitionRefused, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
