"""Read direct session origin from existing Worktrees custody."""

from __future__ import annotations

import stat
import time
from pathlib import Path
from subprocess import TimeoutExpired

import yaml

from . import (
    app_footprint, config_authority, execution_spaces, git_acquisition_budget,
    project_state, session_projection, tracking, tracking_claims,
)

SCHEMA = "agent-worktrees.telemetry-origin.v1"
_MAX_RECORD_BYTES = 1024 * 1024
_ANCHOR_GIT_BUDGET_SECONDS = 3


def _read_record(
    path: Path, project: str, worktree_id: str, session_id: str,
) -> tracking.WorktreeRecord | None:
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
        or data.get("status") not in {"active", "complete", "completed", "pushed"}
        or ("origin" in data and data["origin"] != "user")
        or data.get("kind", "session") not in {"session", "bridge"}
    ):
        return None
    rows = data.get("sessions")
    if not isinstance(rows, list):
        return None
    matches = [
        row for row in rows if isinstance(row, dict) and row.get("session_id") == session_id
    ]
    if len(matches) != 1 or matches[0].get("state", "active") != "active":
        return None
    try:
        return tracking.parse_record_data(data, path=path)
    except (AttributeError, KeyError, OverflowError):
        return None


def _has_delegation(record: tracking.WorktreeRecord, state_root: Path) -> bool:
    if record.parent_session and record.session_entry(record.parent_session) is None:
        return True
    if not record.owner_ref:
        return bool(record.controllers)
    ref = tracking_claims.parse_claim_ref(record.owner_ref)
    if not (ref and ref.is_anchor and ref.project == record.repo and not ref.session):
        return True
    with git_acquisition_budget.acquisition_budget(
        time.monotonic() + _ANCHOR_GIT_BUDGET_SECONDS, no_replace_objects=True,
    ):
        config = config_authority.load_project_authority_config(
            record.repo, path=state_root / "config.yaml", record=record,
        )
        local = execution_spaces.current_execution_context(config)
    if ref.machine != local.execution_machine:
        return True
    return any(
        relation.kind != "worktree"
        or relation.source != "owner-ref"
        or relation.controller_session_id is not None
        or not relation.controller_ref
        or tracking_claims.parse_claim_ref(relation.controller_ref) != ref
        for relation in record.controllers
    )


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
    if metadata["relation_set_incomplete"]:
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
    record = _read_record(
        root / "worktrees" / f"{worktree_id}.yaml", project, worktree_id, session_id,
    )
    if (
        record is None
        or record.controller_metadata_opaque
        or record.caller_worktree
        or record.dispatch_attempt is not None
        or record.dispatch_attempt_opaque
        or _has_delegation(record, root)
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
    except (
        execution_spaces.ExecutionSpaceError, TimeoutExpired, OSError, TypeError,
        ValueError, yaml.YAMLError,
    ):
        origin = None
    return {
        "schema": SCHEMA,
        "state": "direct" if origin is not None else "unknown",
        "origin": origin,
    }
