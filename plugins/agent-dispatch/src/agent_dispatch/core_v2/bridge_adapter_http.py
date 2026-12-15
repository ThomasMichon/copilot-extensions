"""HTTP response and error-classification helpers for ``HttpKeyedBridgeClient``."""

from __future__ import annotations

import json
from typing import Any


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
