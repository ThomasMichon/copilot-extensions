"""Pure status, vote, and payload reduction helpers for the standalone Azure DevOps driver."""

from __future__ import annotations

import hashlib
import json
from typing import Any


def ado_error_detail(payload: Any) -> str:
    if isinstance(payload, dict):
        msg = payload.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg.strip()
    return str(payload)[:300]


def derive_ado_review_decision(reviewers: list[Any]) -> str:
    votes: list[int] = []
    for item in reviewers:
        if isinstance(item, dict):
            vote = item.get("vote")
            if isinstance(vote, int) and vote != 0:
                votes.append(vote)
    if any(v < 0 for v in votes):
        return "CHANGES_REQUESTED"
    if any(v > 0 for v in votes):
        return "APPROVED"
    return ""


def votes_observation(reviewers: list[Any]) -> dict[str, Any]:
    entries = sorted(
        (
            str(r.get("id") or r.get("uniqueName") or r.get("displayName") or ""),
            int(r.get("vote") or 0),
        )
        for r in reviewers
        if isinstance(r, dict)
    )
    digest = hashlib.sha256(
        json.dumps(entries, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"fingerprints": {"votes": digest}}


def derive_ado_checks_state(
    statuses: list[Any],
    *,
    latest_iteration_id: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Reduce ADO PR statuses scoped to ``latest_iteration_id`` (plus unscoped) using latest per context."""
    latest_by_context: dict[tuple[str, str], tuple[tuple[str, int], dict[str, Any]]] = {}
    for idx, item in enumerate(statuses):
        if not isinstance(item, dict):
            continue
        raw_iter = item.get("iterationId")
        if latest_iteration_id is not None and isinstance(raw_iter, int) and raw_iter > 0:
            if raw_iter != latest_iteration_id:
                continue
        ctx = item.get("context") or {}
        genre = str(ctx.get("genre") or "") if isinstance(ctx, dict) else ""
        name_part = str(ctx.get("name") or "") if isinstance(ctx, dict) else ""
        ctx_key = (genre.casefold(), name_part.casefold())
        ts = str(item.get("updatedDate") or item.get("creationDate") or "")
        raw_id = item.get("id")
        item_id = raw_id if type(raw_id) is int else idx
        rank = (ts, item_id)
        prev = latest_by_context.get(ctx_key)
        if prev is None or rank >= prev[0]:
            latest_by_context[ctx_key] = (rank, item)

    checks: list[dict[str, Any]] = []
    states: set[str] = set()
    for _, item in latest_by_context.values():
        raw_state = str(item.get("state") or "").lower()
        ctx = item.get("context") or {}
        name = (
            f"{ctx.get('genre', '')}/{ctx.get('name', '')}".strip("/")
            if isinstance(ctx, dict)
            else ""
        )
        checks.append({
            "name": name,
            "status": raw_state,
            "conclusion": raw_state,
            "url": str(item.get("targetUrl") or ""),
            "description": str(item.get("description") or ""),
            "iteration_id": item.get("iterationId"),
            "kind": "ado_status",
        })
        if raw_state:
            states.add(raw_state)
    if not states:
        return "", checks
    if states & {"failed", "error"}:
        return "failure", checks
    if states & {"pending", "notset"}:
        return "pending", checks
    if states <= {"succeeded", "notapplicable"}:
        return "success", checks
    return "pending", checks


def normalize_branch_ref(branch: str) -> str:
    cleaned = branch.strip()
    if cleaned.startswith("refs/heads/"):
        return cleaned
    return f"refs/heads/{cleaned}"


__all__ = [
    "ado_error_detail",
    "derive_ado_checks_state",
    "derive_ado_review_decision",
    "normalize_branch_ref",
    "votes_observation",
]
