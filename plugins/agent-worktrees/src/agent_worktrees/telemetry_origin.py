"""Read direct session origin from existing Worktrees custody."""

from __future__ import annotations

from . import project_state, session_projection

SCHEMA = "agent-worktrees.telemetry-origin.v1"


def origin_report(session_id: str | None) -> dict[str, object]:
    """Project a direct origin for an exact, owner-supplied session identity."""
    unknown: dict[str, object] = {"schema": SCHEMA, "state": "unknown", "origin": None}
    if not session_id:
        return unknown

    record = session_projection.reciprocal_local_binding(session_id)
    if (
        record is None
        or record.status not in {"active", "complete", "completed", "pushed"}
        or record.kind == "system"
        or record.resolved_origin != "user"
        or record.active_controllers
        or record.caller_worktree
        or record.dispatch_attempt is not None
        or record.dispatch_attempt_opaque
    ):
        return unknown
    entry = record.session_entry(session_id)
    if entry is None or entry.state != "active" or record.resolved_head_session != session_id:
        return unknown
    try:
        repository_id = project_state.canonical_repository_id(record.repo)
    except (OSError, ValueError):
        return unknown
    return {
        "schema": SCHEMA,
        "state": "direct",
        "origin": {"repository_id": repository_id, "worktree_id": record.worktree_id},
    }
