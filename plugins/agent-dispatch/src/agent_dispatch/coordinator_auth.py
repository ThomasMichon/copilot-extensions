"""Authentication helpers for coordinator-only routes."""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.responses import JSONResponse

from .control_authority import ControlAuthority, as_control_authority
from .control_authority import ControlTokenLike as ControlTokenLike
from .control_token import scoped_control_token as scoped_control_token
from .local_control_ipc import LOCAL_OS_PEER_SCOPE_KEY, LocalOSPeer
from .queue_writer_epoch import WriterEpochRefused
from .task_scope import TASK_SCOPE_HEADER, TaskScopeTokenError, verify_task_scope_token
from .task_closeout_authority import CLOSEOUT_ROUTES

TASK_SCOPE_ROUTES = CLOSEOUT_ROUTES | frozenset({
    ("GET", "/tasks/{task_id}"),
    ("GET", "/tasks/{task_id}/payload"),
    ("GET", "/tasks/{task_id}/pool-start/contract"),
    ("POST", "/tasks/{task_id}/start"),
    ("POST", "/tasks/{task_id}/pool-start"),
    ("POST", "/tasks/{task_id}/progress"),
    ("POST", "/tasks/{task_id}/heartbeat"),
    ("POST", "/tasks/{task_id}/complete"),
    ("POST", "/tasks/{task_id}/abandon"),
    ("POST", "/tasks/{task_id}/suspend-for-update"),
})


def install_scope_boundary(app: FastAPI, is_active: Any) -> None:
    @app.middleware("http")
    async def deny_scoped_non_task_surfaces(
        request: Request, call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        # Mounted apps and generated documentation bypass APIRoute dependencies.
        path = request.url.path
        if is_active is not None and path not in {"/health", "/drain", "/undrain", "/shutdown"}:
            from .coordinator_loops import _route_active

            if not await _route_active(is_active):
                return JSONResponse(
                    status_code=503, content={"detail": "coordinator does not own the active route"},
                )
        if TASK_SCOPE_HEADER in request.headers and (
            path == "/mcp" or path.startswith("/mcp/")
            or path in {app.docs_url, app.redoc_url, app.openapi_url, "/docs/oauth2-redirect"}
        ):
            return JSONResponse(
                status_code=403, content={"detail": "route does not accept task authority"},
            )
        return await call_next(request)


CONTROL_TEMPORARILY_UNAVAILABLE = "control authority temporarily unavailable"


def current_control_or_503(control_token: str | ControlAuthority | None) -> str | None:
    """Resolve configured control authority on demand.

    ``None`` when it is not configured at all; 503 (retryable) when it is
    configured but its secret cannot currently be resolved.
    """
    authority = as_control_authority(control_token)
    if not authority.configured:
        return None
    value = authority.current()
    if value is None:
        raise HTTPException(status_code=503, detail=CONTROL_TEMPORARILY_UNAVAILABLE)
    return value


def _make_auth(token: str | None, control_token: str | ControlAuthority | None) -> Callable[..., None]:
    bearer = HTTPBearer(auto_error=False)
    authority = as_control_authority(control_token)

    def check(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer),  # noqa: B008
    ) -> None:
        raw = request.headers.get(TASK_SCOPE_HEADER)
        if raw is not None:
            control = current_control_or_503(authority)
            if not control:
                raise HTTPException(status_code=401, detail="task-scoped authority unavailable")
            try:
                scope = verify_task_scope_token(control, raw)
            except TaskScopeTokenError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            route = request.scope.get("route")
            if (request.method, getattr(route, "path", None)) not in TASK_SCOPE_ROUTES:
                raise HTTPException(status_code=403, detail="route does not accept task authority")
            request.state.task_scope = scope
            from .task_authority import resolve_task_authority
            from .task_closeout_authority import resolve_closeout_authority

            try:
                if (request.method, getattr(route, "path", None)) in CLOSEOUT_ROUTES:
                    resolve_closeout_authority(
                        request, request.app.state.queue, request.app.state.task_fencing_guard,
                        request.path_params["task_id"],
                    )
                else:
                    resolve_task_authority(
                        request, request.app.state.queue, request.app.state.task_fencing_guard,
                        request.path_params["task_id"], None,
                    )
            except WriterEpochRefused:
                raise HTTPException(status_code=409, detail="coordinator writer epoch unavailable") from None
            return
        peer = request.scope.get(LOCAL_OS_PEER_SCOPE_KEY)
        if (
            isinstance(peer, LocalOSPeer)
            and peer.authenticated
            and "authorization" not in request.headers
        ):
            request.state.local_os_peer = peer
            request.state.data_token_match_v1 = False
            return
        data_token_match = bool(
            token and creds is not None and secrets.compare_digest(creds.credentials, token)
        )
        request.state.data_token_match_v1 = data_token_match
        if token is None:
            return
        if data_token_match:
            return
        control = current_control_or_503(authority) if creds is not None else None
        if control and creds is not None and secrets.compare_digest(creds.credentials, control):
            return
        raise HTTPException(status_code=401, detail="invalid or missing bearer token")

    return check


def _make_control_auth(
    control_token: str | ControlAuthority | None,
    on_reject: Callable[[str, dict[str, object]], None],
    *,
    operation: str = "transition",
    rejection_event: str = "producer_scope.transition_rejected",
    code_prefix: str = "producer_control",
    unavailable_message: str = "managed producer transitions require a configured control token",
    forbidden_message: str = "invalid or missing producer control bearer",
) -> Callable[..., None]:
    bearer = HTTPBearer(auto_error=False)
    authority = as_control_authority(control_token)

    def check(
        request: Request,
        creds: HTTPAuthorizationCredentials | None = Depends(bearer),  # noqa: B008
    ) -> None:
        if TASK_SCOPE_HEADER in request.headers:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": f"{code_prefix}_forbidden",
                    "operation": operation,
                    "reason": "task_scope_not_allowed",
                    "message": "route does not accept task authority",
                    "retryable": False,
                },
            )
        peer = request.scope.get(LOCAL_OS_PEER_SCOPE_KEY)
        if (
            isinstance(peer, LocalOSPeer)
            and peer.authenticated
            and "authorization" not in request.headers
        ):
            request.state.local_os_peer = peer
            return
        control = authority.current() if authority.configured else None
        if control is None:
            configured = authority.configured
            detail = {
                "code": f"{code_prefix}_unavailable",
                "operation": operation,
                "reason": (
                    "control_authority_temporarily_unavailable" if configured
                    else "control_authority_not_configured"
                ),
                "message": CONTROL_TEMPORARILY_UNAVAILABLE if configured else unavailable_message,
                "retryable": configured,
            }
            on_reject(
                rejection_event,
                {key: value for key, value in detail.items() if key != "message"},
            )
            raise HTTPException(
                status_code=503,
                detail=detail,
            )
        if creds is None or not secrets.compare_digest(creds.credentials, control):
            detail = {
                "code": f"{code_prefix}_forbidden",
                "operation": operation,
                "reason": "invalid_control_authority",
                "message": forbidden_message,
                "retryable": False,
            }
            on_reject(
                rejection_event,
                {key: value for key, value in detail.items() if key != "message"},
            )
            raise HTTPException(
                status_code=403,
                detail=detail,
            )

    return check
