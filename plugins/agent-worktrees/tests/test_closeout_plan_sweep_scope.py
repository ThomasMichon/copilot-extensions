"""Closeout plans cannot authorize project-wide claim mutation."""

from pathlib import Path

import pytest

from agent_worktrees import closeout_plan_cli, session_lease, tracking, tracking_claims


def test_closeout_claim_sweeps_are_manual_project_wide_previews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = tracking.WorktreeRecord(
        worktree_id="parent", repo="example", machine="host", platform="linux",
        branch="worktree/parent", worktree_path=str(tmp_path),
        started_at="2026-01-01T00:00:00Z", status="finalized",
        last_resumed_at="2026-01-01T00:00:00Z", resume_count=0,
        title="Synthetic parent", completed_at="2026-01-01T00:00:00Z",
        resources=[
            tracking_claims.ResourceClaim(
                kind="session", ref="host/example/parent#expired", state="active",
            ),
        ],
    )
    monkeypatch.setattr(session_lease, "expired_finalized_self_claim", lambda *_: True)
    blockers, steps, child_steps = closeout_plan_cli._collect_node_blockers_and_steps(
        record, "example", "root", "completed", 0, child_steps_present=True,
        child_claim_settlements=[
            ("example", "final", "host/example/final", "sweep-finalized", ""),
            ("example", "active", "host/example/active", "sweep-active", ""),
        ],
    )
    selected = {
        step["category"]: step
        for step in [*steps, *(step for _, _, step in child_steps)]
        if step["category"] in {
            "settle-finalized-child-claim", "settle-child-claim", "sweep-expired-session-claims",
        }
    }
    assert len(selected) == 3
    for step in selected.values():
        assert step["command"] == "agent-worktrees --project example claims sweep --json"
        assert step["safe_automatic"] is False
        assert "project-wide" in step["summary"]
    for code in ("unsettled-finalized-child-claim", "expired-self-session-claims"):
        assert next(blocker for blocker in blockers if blocker["code"] == code)[
            "safe_automatic"
        ] is False
