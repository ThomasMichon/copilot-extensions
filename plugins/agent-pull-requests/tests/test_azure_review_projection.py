"""Isolated agent-pull-requests tests for ADO repository_state, reviewer, and author projection."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agent_pull_requests import repository_author, repository_reviewer
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.watch_contract import PRSnapshot
from agent_pull_requests.watch_replay_store import ReplayStore

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_TARGET = "c" * 40
AUTHOR = "11111111-1111-1111-1111-111111111111"
REVIEWER = "22222222-2222-2222-2222-222222222222"
T1_VOTE = "2026-12-16T10:05:00Z"
T2_VOTE = "2026-12-16T10:12:00Z"
NOW = 1_797_418_800  # 2026-12-16T11:00:00Z


def _ado_snapshot(
    *,
    head_sha: str,
    reviews: list[dict[str, Any]],
    reviews_complete: bool = True,
) -> PRSnapshot:
    native = {
        "schema": "agent-worktrees.pr-snapshot",
        "version": 1,
        "provider": "azure-devops",
        "api_base": "https://dev.azure.com/example",
        "repo": "Project/repository",
        "pr": 42,
        "pr_state": "open",
        "merged": False,
        "head_sha": head_sha,
        "base_ref": "main",
        "base_sha": SHA_TARGET,
        "mergeable": True,
        "checks_state": "success",
        "checks_complete": True,
        "title": "ADO test PR",
        "draft": False,
        "author": AUTHOR,
        "reviews": reviews,
        "reviews_complete": reviews_complete,
        "check_failures": [],
        "updated_at": None,
        "observation": None,
    }
    return PRSnapshot(
        pr_state="open", merged=False, head_sha=head_sha,
        mergeable="MERGEABLE", review_decision="", checks_state="success",
        updated_at="", provider="azure-devops", native_snapshot=native,
    )


def _project_actions(
    tmp_path: Path, snapshots: list[tuple[int, PRSnapshot]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    now = NOW
    store = ReplayStore(
        tmp_path, "ns-ado", clock=lambda: now,
        repository_cache=True, repository_continuing=True, repository_activity=True,
    )
    store.provision()
    identity = RepositoryIdentity(
        "ns-ado", "azure-devops", "https://dev.azure.com/example", "ado", "Project/repository",
    )
    proj = RepositoryProjection(store, (identity,))
    for obs_at, snap in snapshots:
        now = obs_at
        proj.apply(
            {identity.key: {"outcome": "complete", "numbers": [42], "pages": 1, "error": ""}},
            {(identity.key, identity.repo, 42): snap},
            expires_at=now + 600,
        )
    state = store._review_transaction(lambda d: d["repository_cache"], expires_at=now + 600)
    rev_proj, actions = repository_reviewer.projection(
        state, identity, "consumer-1", reviewer=REVIEWER, now=now + 10, max_age_seconds=1800,
    )
    pull = state["repositories"][0]["pulls"][0]
    auth_act = repository_author.next_action(pull, now=now + 10, max_age_seconds=1800)
    return {"projection": rev_proj, "actions": actions}, auth_act


def test_ado_repository_reviewer_and_author_projection_and_merge_consent_withhold(
    tmp_path: Path,
) -> None:
    # 1. Withdrawn / no standing review -> reviewer gets initial_verdict, author gets await_review.
    rev_w, auth_w = _project_actions(tmp_path / "w", [(NOW, _ado_snapshot(head_sha=SHA_B, reviews=[]))])
    assert [a["action"] for a in rev_w["actions"]] == ["initial_verdict"]
    assert auth_w["action"] == "await_review"

    # 2. Stale approval on iter 1 (+10@A) while head moves A -> B -> reviewer gets new_verdict,
    # author gets await_review (approval-on-earlier-head).
    review_a = {
        "id": 10, "state": "APPROVED", "user": REVIEWER,
        "commit_id": SHA_A, "dismissed": False, "submitted_at": T1_VOTE,
    }
    rev_s, auth_s = _project_actions(
        tmp_path / "stale",
        [
            (NOW - 60, _ado_snapshot(head_sha=SHA_A, reviews=[review_a])),
            (NOW, _ado_snapshot(head_sha=SHA_B, reviews=[review_a])),
        ],
    )
    assert [a["action"] for a in rev_s["actions"]] == ["new_verdict"]
    assert auth_s["action"] == "await_review" and auth_s["reason"] == "approval-on-earlier-head"

    # 3. Current-head approval (+10@B): reviewer gets no action (reviewed-base-unknown),
    # and author withholds merge_consent because ADO policy gates are unverified!
    review_b_ok = {
        "id": 14, "state": "APPROVED", "user": REVIEWER,
        "commit_id": SHA_B, "dismissed": False, "submitted_at": T2_VOTE,
    }
    rev_ok, auth_ok = _project_actions(
        tmp_path / "ok", [(NOW, _ado_snapshot(head_sha=SHA_B, reviews=[review_b_ok]))],
    )
    assert rev_ok["actions"] == []
    assert rev_ok["projection"]["unavailable"] == [{"pr": 42, "reason": "reviewed-base-unknown"}]
    assert auth_ok["action"] == "unknown" and auth_ok["reason"] == "ado-policy-gates-unverified"

    # 4. Current-head changes requested (-5/-10) -> author gets address_review.
    review_b_cr = {
        "id": 15, "state": "CHANGES_REQUESTED", "user": REVIEWER,
        "commit_id": SHA_B, "dismissed": False, "submitted_at": T2_VOTE,
    }
    rev_cr, auth_cr = _project_actions(
        tmp_path / "cr", [(NOW, _ado_snapshot(head_sha=SHA_B, reviews=[review_b_cr]))],
    )
    assert rev_cr["actions"] == []
    assert auth_cr["action"] == "address_review"

    # 5. Silent reset on head (DISMISSED@head) fails closed in reviewer view.
    review_b_dis = {
        "id": 16, "state": "DISMISSED", "user": REVIEWER,
        "commit_id": SHA_B, "dismissed": True, "submitted_at": T2_VOTE,
    }
    rev_d, auth_d = _project_actions(
        tmp_path / "dis", [(NOW, _ado_snapshot(head_sha=SHA_B, reviews=[review_b_dis]))],
    )
    assert rev_d["actions"] == []
    assert rev_d["projection"]["unavailable"] == [{"pr": 42, "reason": "review-dismissed"}]
    assert auth_d["action"] == "await_review"
