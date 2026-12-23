"""Read direct session origin from existing Worktrees custody."""

from __future__ import annotations

import stat
from pathlib import Path

import yaml

from . import app_footprint, project_state, session_projection, tracking, tracking_claims

SCHEMA = "agent-worktrees.telemetry-origin.v1"
_MAX_RECORD_BYTES = 1024 * 1024


def _read_record(path: Path, project: str, worktree_id: str) -> tracking.WorktreeRecord | None:
    if (
        project_state._is_link_or_reparse(path.parent)
        or project_state._is_link_or_reparse(path)
        or not stat.S_ISREG(path.lstat().st_mode)
    ):
        return None
    with path.open("rb") as handle:
        raw = handle.read(_MAX_RECORD_BYTES + 1)
    if len(raw) > _MAX_RECORD_BYTES:
        return None
    data = tracking._yaml_safe_load(raw.decode("utf-8"))
    if (
        not isinstance(data, dict)
        or data.get("repo") != project
        or data.get("worktree_id") != worktree_id
        or ("origin" in data and data["origin"] != "user")
        or data.get("kind", "session") not in {"session", "bridge"}
    ):
        return None
    return tracking.parse_record_data(data, path=path)


def _legacy_delegation(record: tracking.WorktreeRecord) -> bool:
    if record.parent_session and record.session_entry(record.parent_session) is None:
        return True
    if record.owner_ref:
        ref = tracking_claims.parse_claim_ref(record.owner_ref)
        return not (ref and ref.is_anchor and ref.project == record.repo and not ref.session)
    return False


def _direct_origin(session_id: str) -> dict[str, str] | None:
    # Name-keyed legacy/app state cannot prove the repository's original identity.
    if not project_state.namespaced() or app_footprint.current() is not None:
        return None
    if session_projection.is_restored(session_id):
        return None
    projection = session_projection.read(session_id)
    if projection is None:
        return None
    metadata = session_projection.projection_metadata(projection)
    if metadata["overflow"] or metadata["omitted_relations"]:
        return None
    bound = [item for item in projection["relations"] if item.get("role") == "bound"]
    if len(bound) != 1:
        return None
    project, worktree_id = bound[0].get("project"), bound[0].get("worktree_id")
    if not all(
        session_projection._safe_identity_token(part) and Path(part).name == part
        for part in (project, worktree_id)
    ):
        return None

    root = project_state._cell_state_root(project)
    record = _read_record(root / "worktrees" / f"{worktree_id}.yaml", project, worktree_id)
    if (
        record is None
        or record.status not in {"active", "complete", "completed", "pushed"}
        or record.active_controllers
        or record.controller_metadata_opaque
        or record.caller_worktree
        or record.dispatch_attempt is not None
        or record.dispatch_attempt_opaque
        or _legacy_delegation(record)
    ):
        return None
    entry = record.session_entry(session_id)
    if entry is None or entry.state != "active" or record.resolved_head_session != session_id:
        return None
    match = session_projection._classify_relation(
        record, session_id, role="bound", projection=projection, restored=False,
        record_loader=session_projection._default_record_loader,
    )
    if match["status"] != "current":
        return None
    return {"repository_id": root.parent.name, "worktree_id": record.worktree_id}


def origin_report(session_id: str | None) -> dict[str, object]:
    """Project a direct origin for an exact, owner-supplied session identity."""
    try:
        origin = _direct_origin(session_id) if session_id else None
    except (OSError, TypeError, ValueError, yaml.YAMLError):
        origin = None
    return {
        "schema": SCHEMA,
        "state": "direct" if origin is not None else "unknown",
        "origin": origin,
    }
