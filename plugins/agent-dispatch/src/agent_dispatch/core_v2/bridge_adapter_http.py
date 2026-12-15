"""HTTP response and error-classification helpers for ``HttpKeyedBridgeClient``."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .supervisor_types import BridgeSessionStatus


def session_item_scopes(item: dict[str, Any]) -> tuple[str, ...]:
    """Extract project/cwd scopes from a ``GET /api/v1/sessions`` item for caller_id matching."""
    scopes: list[str] = []
    for key in ("project", "cwd"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            scopes.append(val.strip())
    target = item.get("target")
    if isinstance(target, dict):
        for key in ("project", "cwd"):
            val = target.get(key)
            if isinstance(val, str) and val.strip():
                scopes.append(val.strip())
    return tuple(scopes)


def extract_created_worktree_id(created: dict[str, Any]) -> str | None:
    creation = created.get("creation")
    if isinstance(creation, dict):
        wt = creation.get("worktree")
        if isinstance(wt, dict) and isinstance(wt.get("id"), str) and wt["id"].strip():
            return str(wt["id"]).strip()
    top = created.get("worktree_id")
    if isinstance(top, str) and top.strip():
        return top.strip()
    return None


def decode_json_optional(raw: bytes) -> Any:
    if not raw or not raw.strip():
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return None


def extract_error_detail(raw: bytes) -> str:
    parsed = decode_json_optional(raw)
    if isinstance(parsed, dict) and parsed.get("detail"):
        return str(parsed["detail"])
    if raw:
        return raw.decode("utf-8", errors="replace").strip()[:300]
    return ""


def parse_resume_required_state(body: Any) -> str | None:
    """Return ``'stopped'``, ``'stopping'``, or ``'disconnected'`` if a 409 body requires Resume."""
    if not isinstance(body, dict):
        return None
    detail = body.get("detail")
    if isinstance(detail, dict):
        code = str(detail.get("code") or "").strip().lower()
        if code == "session_stopping":
            return "stopping"
        if code == "session_stopped":
            return "stopped"
        if code == "session_not_running":
            return "disconnected"
        if detail.get("requires_resume") is True:
            raw_status = str(detail.get("status") or "").strip().lower()
            return raw_status if raw_status in {"stopped", "stopping", "disconnected"} else "stopped"
        return None
    if isinstance(detail, str):
        lower = detail.strip().lower()
        if lower == "session_stopping" or lower.startswith("session_stopping:"):
            return "stopping"
        if lower == "session_stopped" or lower.startswith("session_stopped:"):
            return "stopped"
        if lower == "session_not_running" or lower.startswith("session_not_running:"):
            return "disconnected"
    return None


def _str_tuple(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, (list, tuple)):
        return tuple(str(x) for x in raw if isinstance(x, str) and x)
    return ()


def parse_session_status_body(body: dict[str, Any], fallback_session_id: str) -> BridgeSessionStatus:
    """Parse ``GET /api/v1/sessions/{id}`` JSON into :class:`BridgeSessionStatus`."""
    from .supervisor_types import BridgeSessionStatus

    raw_q = body.get("pending_queue_count", body.get("queued_prompts"))
    pending_q = int(raw_q) if isinstance(raw_q, int) and not isinstance(raw_q, bool) else None
    raw_state = "stopping" if body.get("stopping") is True else str(body["status"]).lower()
    raw_quiescent = body.get("quiescent")
    quiescent = raw_quiescent if isinstance(raw_quiescent, bool) else None
    return BridgeSessionStatus(
        session_id=str(body.get("session_id") or fallback_session_id),
        state=raw_state,
        pending_queue_count=pending_q,
        quiescent=quiescent,
        reattach_pending=bool(body.get("reattach_pending", False)),
        active_background_tasks=_str_tuple(body.get("active_background_tasks")),
        active_background_shells=_str_tuple(body.get("active_background_shells")),
        active_schedules=_str_tuple(body.get("active_schedules")),
        active_subscriptions=_str_tuple(body.get("active_subscriptions")),
        busy_reasons=_str_tuple(body.get("busy_reasons")),
    )
