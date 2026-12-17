"""End-to-end acceptance tests for Slice 2A-2: iteration-aware ADO review projection."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import repository_author, repository_reviewer
from agent_pull_requests.repository_contract import RepositoryIdentity
from agent_pull_requests.repository_projection import RepositoryProjection
from agent_pull_requests.watch_contract import PRSnapshot as WatchPRSnapshot
from agent_pull_requests.watch_replay_store import ReplayStore
from agent_worktrees.pr_observation_config import ObservationConfig
from agent_worktrees.pr_snapshot import PRSnapshot as WorktreePRSnapshot
from agent_worktrees.providers import azure_observation as ado
from agent_worktrees.providers.azure_devops import AzureDevOpsProvider
from agent_worktrees.providers.azure_observation_reads import Collection
from agent_worktrees.providers.base import ProviderError

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_TARGET = "c" * 40
SHA_MERGE = "d" * 40
AUTHOR = "11111111-1111-1111-1111-111111111111"
REVIEWER = "22222222-2222-2222-2222-222222222222"
GROUP_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
T1 = "2026-12-16T10:00:00Z"
T1_VOTE = "2026-12-16T10:05:00Z"
T2 = "2026-12-16T10:10:00Z"
T2_VOTE1 = "2026-12-16T10:12:00Z"
T2_VOTE2 = "2026-12-16T10:14:00Z"
T2_VOTE3 = "2026-12-16T10:16:00Z"
T3 = "2026-12-16T10:20:00Z"
NOW = 1_797_418_800  # 2026-12-16T11:00:00Z


def _vote_row(actor: str, value: int, *, group: bool = False) -> dict[str, Any]:
    return {
        "id": actor, "displayName": actor, "vote": value,
        "isRequired": False, "isContainer": group, "votedFor": [],
    }


def _vote_thread(tid: int, actor: str, value: int, at: str) -> dict[str, Any]:
    return {
        "id": tid,
        "publishedDate": at,
        "lastUpdatedDate": at,
        "isDeleted": False,
        "comments": [{"id": 1, "commentType": "system", "content": f"voted {value}"}],
        "properties": {
            "CodeReviewThreadType": {"$value": "VoteUpdate"},
            "CodeReviewVoteResult": {"$value": str(value)},
            "CodeReviewVotedByIdentity": {"$value": "1"},
        },
        "identities": {"1": {"id": actor}},
    }


def _iter_row(iid: int, sha: str, at: str, *, reason: str = "push") -> dict[str, Any]:
    return {
        "id": iid,
        "createdDate": at,
        "sourceRefCommit": {"commitId": sha},
        "targetRefCommit": {"commitId": SHA_TARGET},
        "reason": reason,
        "push": {"date": at},
    }


class _StubReader:
    def __init__(
        self,
        *,
        head: str,
        reviewers: list[dict[str, Any]],
        iterations: list[dict[str, Any]],
        threads: list[dict[str, Any]],
        after: dict[str, Any] | None = None,
    ) -> None:
        self.data: dict[str, Any] = {
            "status": "active",
            "mergeStatus": "succeeded",
            "title": "ADO test PR",
            "isDraft": False,
            "createdBy": {"id": AUTHOR},
            "lastMergeSourceCommit": {"commitId": head},
            "lastMergeTargetCommit": {"commitId": SHA_TARGET},
            "lastMergeCommit": {"commitId": SHA_MERGE},
            "targetRefName": "refs/heads/main",
            "repository": {
                "id": "repo-id", "name": "repository",
                "project": {"id": "proj-id", "name": "Project"},
            },
            "reviewers": reviewers,
        }
        self.after = after
        self.iter_col = Collection(tuple(iterations))
        self.thread_col = Collection(tuple(threads))
        self.calls = 0

    def pr(self) -> dict[str, Any]:
        self.calls += 1
        if self.after is not None and self.calls > 1:
            return deepcopy(self.after)
        return deepcopy(self.data)

    def iterations(self) -> Collection:
        return self.iter_col

    def threads(self) -> Collection:
        return self.thread_col

    def statuses(self) -> Collection:
        return Collection()

    def configurations(self, *_a: Any) -> Collection:
        return Collection()

    def evaluations(self, *_a: Any) -> Collection:
        return Collection()


def _to_watch_snapshot(wt: WorktreePRSnapshot, *, repo: str, number: int) -> WatchPRSnapshot:
    native = {
        "schema": "agent-worktrees.pr-snapshot",
        "version": 1,
        "provider": "azure-devops",
        "api_base": wt.endpoint,
        "repo": repo,
        "pr": number,
        "pr_state": wt.pr_state,
        "merged": wt.merged,
        "head_sha": wt.head_sha,
        "base_ref": wt.base_ref,
        "base_sha": wt.base_sha,
        "mergeable": wt.mergeable,
        "checks_state": "success",
        "checks_complete": True,
        "title": wt.title,
        "draft": wt.draft,
        "author": wt.author,
        "reviews": [
            {
                "id": r.id, "state": r.state, "user": r.user,
                "commit_id": r.commit_id, "dismissed": r.dismissed,
                "submitted_at": r.submitted_at,
            }
            for r in wt.reviews
        ],
        "reviews_complete": wt.reviews_complete,
        "check_failures": [],
        "updated_at": None,
        "observation": None,
    }
    return WatchPRSnapshot(
        pr_state=wt.pr_state, merged=wt.merged, head_sha=wt.head_sha,
        mergeable="MERGEABLE", review_decision="", checks_state="success",
        updated_at="", provider="azure-devops", native_snapshot=native,
    )


def _capture(reader: _StubReader, *, comments: bool = False) -> WorktreePRSnapshot:
    cfg = ObservationConfig(
        enabled=True, reviews=True, comments=comments,
        policies=False, builds=False, approval_after_push=False,
    )
    return ado.get_snapshot(
        AzureDevOpsProvider(), "Project/repository", 42,
        api_base="https://dev.azure.com/example", token="tok",
        observation=cfg, reader_factory=lambda *_a, **_k: reader,
    )


def _project_actions(
    tmp_path: Path, snapshots: list[tuple[int, WorktreePRSnapshot]],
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
            {(identity.key, identity.repo, 42): _to_watch_snapshot(snap, repo=identity.repo, number=42)},
            expires_at=now + 600,
        )
    state = store._review_transaction(lambda d: d["repository_cache"], expires_at=now + 600)
    rev_proj, actions = repository_reviewer.projection(
        state, identity, "consumer-1", reviewer=REVIEWER, now=now + 10, max_age_seconds=1800,
    )
    pull = state["repositories"][0]["pulls"][0]
    auth_act = repository_author.next_action(pull, now=now + 10, max_age_seconds=1800)
    return {"projection": rev_proj, "actions": actions}, auth_act


def test_ado_vote_push_withdraw_reapprove_withdraw_and_policy_withhold_end_to_end(tmp_path: Path) -> None:
    # 1. +10@A -> push B -> 0@B -> +10@B -> 0@B (exact live PR 2540171 sequence):
    # Withdrawal does NOT emit synthetic DISMISSED@B; reviewer gets initial_verdict, author gets await_review.
    reader_withdrawn = _StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 0), _vote_row(GROUP_ID, 0, group=True)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2)],
        threads=[
            _vote_thread(10, REVIEWER, 10, T1_VOTE),
            _vote_thread(11, REVIEWER, 0, T2_VOTE1),
            _vote_thread(12, REVIEWER, 10, T2_VOTE2),
            _vote_thread(13, REVIEWER, 0, T2_VOTE3),
            # Malformed unrelated non-vote comment must NOT invalidate vote evidence when comments=False.
            {"id": 99, "isDeleted": False, "comments": [{"commentType": "not-a-valid-type"}]},
        ],
    )
    snap_w = _capture(reader_withdrawn, comments=False)
    assert snap_w.reviews_complete is True
    assert snap_w.reviews == ()
    assert snap_w.commit_shas == ()  # Never fabricates ancestry from iteration tips!
    rev_res, auth_res = _project_actions(tmp_path / "w", [(NOW, snap_w)])
    assert [a["action"] for a in rev_res["actions"]] == ["initial_verdict"]
    assert rev_res["projection"]["unavailable"] == []
    assert auth_res["action"] == "await_review"

    # 2. Stale approval on iter 1 (+10@A) while head moves A -> B (odsp-web resetOnSourcePush: false):
    # Cache sees A (approved) then B (still standing +10 from iter 1) -> reviewer gets new_verdict,
    # author gets await_review (approval-on-earlier-head), NOT merge_consent!
    snap_a = _capture(_StubReader(
        head=SHA_A,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    ))
    snap_b = _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    ))
    assert snap_a.reviews_complete is True and snap_b.reviews_complete is True
    assert snap_b.reviews[0].commit_id == SHA_A
    rev_res2, auth_res2 = _project_actions(tmp_path / "stale", [(NOW - 60, snap_a), (NOW, snap_b)])
    assert [a["action"] for a in rev_res2["actions"]] == ["new_verdict"]
    assert auth_res2["action"] == "await_review"
    assert auth_res2["reason"] == "approval-on-earlier-head"

    # 3. Current-head approval (+10@B): reviewer is head-reviewed (no action),
    # and author withholds merge_consent because ADO policy gates are unverified!
    snap_head_ok = _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE), _vote_thread(14, REVIEWER, 10, T2_VOTE1)],
    ))
    rev_res3, auth_res3 = _project_actions(tmp_path / "head_ok", [(NOW, snap_head_ok)])
    assert rev_res3["actions"] == []
    assert rev_res3["projection"]["unavailable"] == [{"pr": 42, "reason": "reviewed-base-unknown"}]
    assert auth_res3["action"] == "unknown"
    assert auth_res3["reason"] == "ado-policy-gates-unverified"

    # 4. Current-head changes requested (-5@B): author gets address_review.
    snap_cr = _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, -5)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2)],
        threads=[_vote_thread(15, REVIEWER, -5, T2_VOTE1)],
    ))
    rev_res4, auth_res4 = _project_actions(tmp_path / "cr", [(NOW, snap_cr)])
    assert rev_res4["actions"] == []
    assert auth_res4["action"] == "address_review"


def test_ado_fail_closed_sha_reuse_silent_reset_mismatch_and_target_move(tmp_path: Path) -> None:
    # 1. A -> B -> A SHA reuse fails closed (reviews_complete=False) rather than aliasing iter 1 onto iter 3.
    snap_aba = _capture(_StubReader(
        head=SHA_A,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2), _iter_row(3, SHA_A, T3)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    ))
    assert snap_aba.reviews_complete is False

    # 2. Silent reset/removal ON head (+10@B in threads, standing 0) emits DISMISSED@B -> review-dismissed.
    snap_silent_head = _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 0)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2)],
        threads=[_vote_thread(12, REVIEWER, 10, T2_VOTE1)],
    ))
    assert snap_silent_head.reviews_complete is True
    rev_sh, auth_sh = _project_actions(tmp_path / "silent_head", [(NOW, snap_silent_head)])
    assert rev_sh["actions"] == []
    assert rev_sh["projection"]["unavailable"] == [{"pr": 42, "reason": "review-dismissed"}]
    assert auth_sh["action"] == "await_review"

    # 3. Silent reset OFF head (+10@A in threads, standing 0 on head B -> resetOnSourcePush) leaves no standing review.
    snap_silent_off = _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 0)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    ))
    assert snap_silent_off.reviews_complete is True
    assert snap_silent_off.reviews == ()
    rev_so, auth_so = _project_actions(tmp_path / "silent_off", [(NOW, snap_silent_off)])
    assert [a["action"] for a in rev_so["actions"]] == ["initial_verdict"]
    assert auth_so["action"] == "await_review"

    # 4. Contradictory history (+10 -> 0 in threads, yet standing +10) fails closed (reviews_complete=False).
    snap_mismatch = _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE), _vote_thread(11, REVIEWER, 0, T2_VOTE1)],
    ))
    assert snap_mismatch.reviews_complete is False

    # 5. Same-SHA retarget (targetRefName changed between first and final PR read) triggers transient retry.
    base_reader = _StubReader(
        head=SHA_A,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    )
    moved = deepcopy(base_reader.data)
    moved["targetRefName"] = "refs/heads/release"
    base_reader.after = moved
    with pytest.raises(ProviderError, match="moved during observation"):
        _capture(base_reader)

    # 6. Iteration ID gap (1, 3 missing 2) fails closed (reviews_complete=False).
    snap_gap = _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(3, SHA_B, T2)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    ))
    assert snap_gap.reviews_complete is False

    # 7. Same-SHA retarget iteration after an earlier vote fails closed (reviews_complete=False).
    snap_retarget = _capture(_StubReader(
        head=SHA_A,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_A, T2, reason="retarget")],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    ))
    assert snap_retarget.reviews_complete is False

    # 8. Reviews-only read (comments=False, resolved_comments=True) does NOT falsely satisfy comments_resolved.
    cfg_res = ObservationConfig(
        enabled=True, reviews=True, comments=False,
        policies=False, builds=False, approval_after_push=False, resolved_comments=True,
    )
    snap_res = ado.get_snapshot(
        AzureDevOpsProvider(), "Project/repository", 42,
        api_base="https://dev.azure.com/example", token="tok",
        observation=cfg_res,
        reader_factory=lambda *_a, **_k: _StubReader(
            head=SHA_A,
            reviewers=[_vote_row(REVIEWER, 10)],
            iterations=[_iter_row(1, SHA_A, T1)],
            threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
        ),
    )
    assert snap_res.reviews_complete is True
    assert snap_res.observation is not None
    comment_gate = next(g for g in snap_res.observation.gates if g.id == "comments_resolved")
    assert comment_gate.state == "unknown"
