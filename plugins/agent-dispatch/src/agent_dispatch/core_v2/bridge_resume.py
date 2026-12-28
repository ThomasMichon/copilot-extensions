"""Pinned-connection resume and preference-override negotiation for ``HttpKeyedBridgeClient``."""

from __future__ import annotations

import urllib.parse
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .models import (
    BridgeAdapterError,
    BridgeSessionNotFoundError,
    BridgeSessionResumePendingError,
)
from .supervisor import BridgeSessionRef

if TYPE_CHECKING:
    from .bridge_adapter import HttpKeyedBridgeClient, _CachedConnection


def _verify_resume_preferences_capability(
    adapter: HttpKeyedBridgeClient,
    conn: _CachedConnection,
) -> _CachedConnection:
    """Verify the exact pinned Bridge connection advertises ``resume_preferences: 1``."""
    if conn.resume_preferences_supported is True:
        return conn
    if conn.resume_preferences_supported is False:
        raise BridgeAdapterError(
            "agent-bridge daemon does not advertise resume_preferences capability; "
            "refusing resume without verified model/effort override"
        )
    _code, health = adapter._request_json(
        "GET", "/health", retry_on_conn_refresh=False, pinned_conn=conn,
    )
    if not isinstance(health, dict):
        raise BridgeAdapterError(
            "agent-bridge /health returned invalid payload; refusing resume with model/effort override"
        )
    caps = health.get("capabilities")
    resume_prefs_ok = isinstance(caps, dict) and caps.get("resume_preferences") == 1
    managed_msg_ok = isinstance(caps, dict) and caps.get("durable_managed_messages") == 1
    quiescent_stop_ok = isinstance(caps, dict) and caps.get("quiescent_stop") == 1
    updated = replace(
        conn,
        managed_messages_supported=conn.managed_messages_supported or managed_msg_ok,
        quiescent_stop_supported=(
            conn.quiescent_stop_supported
            if conn.quiescent_stop_supported is not None
            else quiescent_stop_ok
        ),
        resume_preferences_supported=resume_prefs_ok,
    )
    with adapter._conn_lock:
        if adapter._cached_conn is conn:
            adapter._cached_conn = updated
    if not resume_prefs_ok:
        raise BridgeAdapterError(
            "agent-bridge daemon does not advertise resume_preferences capability; "
            "refusing resume without verified model/effort override"
        )
    return updated


def resume_session(
    adapter: HttpKeyedBridgeClient,
    bridge_session_id: str,
    *,
    allow_already_active: bool = False,
) -> BridgeSessionRef:
    """Resume a Bridge session in place, verifying lane model/effort overrides when configured."""
    from .bridge_adapter_http import extract_created_worktree_id as _extract_created_worktree_id

    quoted = urllib.parse.quote(bridge_session_id, safe="")
    req_body: dict[str, Any] = {}
    if adapter._model:
        req_body["model"] = adapter._model
    if adapter._effort:
        req_body["effort"] = adapter._effort
    has_override = bool(req_body)

    if has_override:
        conn = _verify_resume_preferences_capability(adapter, adapter._connection())
        code, body = adapter._request_json(
            "POST",
            f"/api/v1/sessions/{quoted}/resume",
            body=req_body,
            allow_statuses=frozenset({404, 409}),
            retry_on_conn_refresh=False,
            settle_404_on_discovered=False,
            pinned_conn=conn,
        )
        if code == 404 and adapter._rediscover_after_404(conn):
            fresh_conn = _verify_resume_preferences_capability(adapter, adapter._connection())
            code, body = adapter._request_json(
                "POST",
                f"/api/v1/sessions/{quoted}/resume",
                body=req_body,
                allow_statuses=frozenset({404, 409}),
                retry_on_conn_refresh=False,
                settle_404_on_discovered=False,
                pinned_conn=fresh_conn,
            )
    else:
        allow_codes = frozenset({404, 409}) if allow_already_active else frozenset({404})
        code, body = adapter._request_json(
            "POST",
            f"/api/v1/sessions/{quoted}/resume",
            body={},
            allow_statuses=allow_codes,
            settle_404_on_discovered=True,
        )

    if code == 404:
        raise BridgeSessionNotFoundError(
            f"agent-bridge session {bridge_session_id!r} not found for resume"
        )
    if code == 409:
        detail = str(body.get("detail") or "") if isinstance(body, dict) else ""
        lower_detail = detail.lower()
        if not has_override and allow_already_active and (
            "is idle, not stopped" in lower_detail
            or "is running, not stopped" in lower_detail
            or "is starting, not stopped" in lower_detail
        ):
            return BridgeSessionRef(session_id=bridge_session_id)
        if has_override and any(
            marker in lower_detail
            for marker in (
                "is stopping",
                "busy or not quiescent",
                "became busy",
                "is running, not stopped",
                "is starting, not stopped",
                "retry resume",
            )
        ):
            raise BridgeSessionResumePendingError(
                f"agent-bridge session {bridge_session_id!r} temporarily busy/stopping during preference resume: {detail}",
                session_id=bridge_session_id,
            )
        raise BridgeAdapterError(
            f"agent-bridge POST /api/v1/sessions/{bridge_session_id}/resume rejected (409): {detail}"
        )
    if not isinstance(body, dict):
        raise BridgeAdapterError(
            f"agent-bridge POST /api/v1/sessions/{bridge_session_id}/resume returned invalid payload"
        )
    resolved_sid = str(body.get("session_id") or bridge_session_id)
    resolved_wt = _extract_created_worktree_id(body)
    raw_status = body.get("status")
    resolved_state = (
        "stopping"
        if body.get("stopping") is True
        else (
            str(raw_status).strip().lower()
            if isinstance(raw_status, str) and raw_status.strip()
            else None
        )
    )
    return BridgeSessionRef(
        session_id=resolved_sid,
        worktree_id=resolved_wt,
        resume_queued=bool(body.get("resume_queued")),
        state=resolved_state,
    )
