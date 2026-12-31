"""Local ASGI RPC validation, two-writer safety enforcement, and execution for Spoke mode."""

from __future__ import annotations

import asyncio
import posixpath
from typing import Any

import httpx

from .federation_wire import RpcRequestFrame, RpcResponseFrame

_READONLY_PERMISSION_DETAIL = {
    "reason": "represented_permission_readonly",
    "message": (
        "Permissions on represented live sessions are read-only and must be "
        "answered in the terminal."
    ),
}


def normalize_rpc_path(raw_path: str) -> str | None:
    if not isinstance(raw_path, str) or not raw_path.startswith("/"):
        return None
    if "?" in raw_path or "#" in raw_path or "\\" in raw_path:
        return None
    normalized = posixpath.normpath(raw_path)
    if not normalized.startswith("/api/v1/"):
        return None
    return normalized


def permission_target_session(path: str) -> tuple[bool, str | None]:
    """Return (is_live_path, session_id) when *path* targets a permission endpoint."""
    stripped = path.rstrip("/")
    parts = stripped.split("/")
    if (
        len(parts) == 6
        and parts[1:3] == ["api", "v1"]
        and parts[5] in {"permission", "permissions"}
    ):
        if parts[3] == "live-sessions":
            return True, parts[4]
        if parts[3] == "sessions":
            return False, parts[4]
    return False, None


async def execute_local_asgi_rpc(
    frame: RpcRequestFrame,
    *,
    app: Any,
    client: httpx.AsyncClient,
    prev_live_sessions: dict[str, dict[str, Any]],
    rpc_timeout_s: float,
) -> RpcResponseFrame:
    """Execute one inbound hub RPC against a spoke daemon's local ASGI app."""
    normalized = normalize_rpc_path(frame.path)
    if normalized is None:
        return RpcResponseFrame(
            rpc_id=frame.rpc_id,
            status_code=400,
            error="Invalid RPC path; must target /api/v1/*",
        )
    is_live_perm, perm_sid = permission_target_session(normalized)
    if perm_sid is not None:
        live_store = getattr(app.state, "live_event_store", None)
        is_represented = is_live_perm or (
            perm_sid in prev_live_sessions
            or (live_store is not None and live_store.get(perm_sid) is not None)
        )
        if frame.method != "POST":
            return RpcResponseFrame(
                rpc_id=frame.rpc_id,
                status_code=405,
                body={"detail": "Permission answers require POST"},
            )
        if is_represented:
            return RpcResponseFrame(
                rpc_id=frame.rpc_id,
                status_code=409,
                body={"detail": _READONLY_PERMISSION_DETAIL},
            )
    timeout = min(frame.timeout_s, rpc_timeout_s)
    kwargs: dict[str, Any] = {"params": frame.query or None, "timeout": timeout}
    if frame.body is not None and frame.method in {"POST", "PUT", "PATCH"}:
        kwargs["json"] = frame.body
    try:
        resp = await asyncio.wait_for(
            client.request(frame.method, normalized, **kwargs),
            timeout=timeout,
        )
    except (asyncio.TimeoutError, httpx.TimeoutException):
        return RpcResponseFrame(
            rpc_id=frame.rpc_id,
            status_code=504,
            error=f"Local ASGI RPC timed out after {timeout:.1f}s",
        )
    headers: dict[str, str] = {}
    ct = resp.headers.get("content-type")
    if ct:
        headers["content-type"] = ct
    body: Any
    if not resp.content:
        body = None
    elif ct and "application/json" in ct.lower():
        try:
            body = resp.json()
        except ValueError:
            body = resp.text
    else:
        body = resp.text
    return RpcResponseFrame(
        rpc_id=frame.rpc_id,
        status_code=resp.status_code,
        headers=headers,
        body=body,
    )


__all__ = [
    "_READONLY_PERMISSION_DETAIL",
    "execute_local_asgi_rpc",
    "normalize_rpc_path",
    "permission_target_session",
]
