"""Strictly typed tests for structured charter metadata and cached terminal PR claim release."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    charter_metadata,
    obligations,
    terminal_claim_reconcile,
    tracking,
    tracking_claims,
    worktrees_current_rows,
)


def _make_record(tracking_dir: Path, worktree_id: str) -> tracking.WorktreeRecord:
    rec = tracking.WorktreeRecord(
        worktree_id=worktree_id,
        branch=f"worktree/{worktree_id}",
        worktree_path=str(tracking_dir / worktree_id),
        repo="example-repo",
        machine="host-a",
        platform="linux",
        started_at="2026-01-01T00:00:00",
        last_resumed_at="2026-01-01T00:00:00",
        resume_count=0,
        title="Example worktree",
        status="active",
        completed_at=None,
    )
    yaml_path = tracking_dir / f"{worktree_id}.yaml"
    tracking.save_record(rec, yaml_path)
    return tracking.load_record(yaml_path)


def test_charter_sidecar_crud_validation_and_selection_row(tmp_path: Path) -> None:
    rec = _make_record(tmp_path, "wt-charter-1")
    assert charter_metadata.load_charter_for_record(rec) is None
    assert "charter" not in worktrees_current_rows.selection_row(rec)

    created = charter_metadata.update_charter(
        tmp_path,
        "wt-charter-1",
        charter_kind="completion",
        root_goal="Ship structured charter metadata",
        effort_ref="efforts/active/demo/README.md",
        delivery_bar="live-verified",
    )
    assert created is not None
    assert created.charter_kind == "completion"
    assert created.root_goal == "Ship structured charter metadata"

    # Partial update preserves omitted fields.
    updated = charter_metadata.update_charter(
        tmp_path,
        "wt-charter-1",
        delivery_bar="merged",
    )
    assert updated is not None
    assert updated.charter_kind == "completion"
    assert updated.root_goal == "Ship structured charter metadata"
    assert updated.effort_ref == "efforts/active/demo/README.md"
    assert updated.delivery_bar == "merged"

    # Cached fleet snapshot selection_row includes charter in O(1).
    row: dict[str, Any] = worktrees_current_rows.selection_row(rec)
    assert row["charter"]["charter_kind"] == "completion"
    assert row["charter"]["delivery_bar"] == "merged"

    # Reject invalid charter_kind and path traversal.
    with pytest.raises(ValueError, match="invalid charter_kind"):
        charter_metadata.update_charter(tmp_path, "wt-charter-1", charter_kind="invalid")
    with pytest.raises(ValueError, match="invalid worktree_id"):
        charter_metadata.charter_path(tmp_path, "../escape")

    # Clearing all fields deletes the sidecar cleanly.
    cleared = charter_metadata.update_charter(
        tmp_path,
        "wt-charter-1",
        charter_kind="",
        root_goal="",
        effort_ref="",
        delivery_bar="",
    )
    assert cleared is None
    assert not charter_metadata.charter_path(tmp_path, "wt-charter-1").exists()


def test_release_cached_terminal_pr_claims_preserves_open_and_non_pr(tmp_path: Path) -> None:
    rec = _make_record(tmp_path, "wt-claims-1")
    rec.prs = [
        tracking.PRRecord(
            number=101,
            url="https://github.com/org/repo/pull/101",
            branch="pr/merged-one",
            repo="org/repo",
            state="merged",
        ),
        tracking.PRRecord(
            number=102,
            url="https://github.com/org/repo/pull/102",
            branch="pr/closed-one",
            repo="org/repo",
            state="closed",
        ),
        tracking.PRRecord(
            number=103,
            url="https://github.com/org/repo/pull/103",
            branch="pr/open-one",
            repo="org/repo",
            state="open",
        ),
    ]
    rec.resources = [
        tracking_claims.ResourceClaim(
            kind="pr", ref="org/repo#101", created_at="2026-01-01T00:00:00", state="active"
        ),
        tracking_claims.ResourceClaim(
            kind="pr",
            ref="https://github.com/org/repo/pull/102",
            created_at="2026-01-01T00:00:00",
            state="at-rest",
        ),
        tracking_claims.ResourceClaim(
            kind="pr", ref="org/repo#103", created_at="2026-01-01T00:00:00", state="active"
        ),
        tracking_claims.ResourceClaim(
            kind="worktree",
            ref="host-a/example-repo/child-1",
            created_at="2026-01-01T00:00:00",
            state="active",
        ),
    ]

    released = terminal_claim_reconcile.release_cached_terminal_pr_claims(rec)
    assert set(released) == {"org/repo#101", "https://github.com/org/repo/pull/102"}
    states = {c.ref: c.state for c in rec.resources}
    assert states["org/repo#101"] == obligations.RELEASED
    assert states["https://github.com/org/repo/pull/102"] == obligations.RELEASED
    assert states["org/repo#103"] == obligations.ACTIVE
    assert states["host-a/example-repo/child-1"] == obligations.ACTIVE
