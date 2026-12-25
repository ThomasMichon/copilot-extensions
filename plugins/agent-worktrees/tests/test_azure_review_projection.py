"""Isolated agent-worktrees tests for iteration-aware fail-closed ADO review projection."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from agent_worktrees.pr_observation_config import ObservationConfig
from agent_worktrees.pr_snapshot import PRSnapshot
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


def _capture(reader: _StubReader, *, comments: bool = False, resolved_comments: bool = False) -> PRSnapshot:
    cfg = ObservationConfig(
        enabled=True, reviews=True, comments=comments,
        policies=False, builds=False, approval_after_push=False,
        resolved_comments=resolved_comments,
    )
    return ado.get_snapshot(
        AzureDevOpsProvider(), "Project/repository", 42,
        api_base="https://dev.azure.com/example", token="tok",
        observation=cfg, reader_factory=lambda *_a, **_k: reader,
    )


def test_ado_review_projection_withdrawals_stale_iterations_and_isolation() -> None:
    # 1. +10@A -> push B -> 0@B -> +10@B -> 0@B withdraws cleanly without synthetic DISMISSED@B.
    snap_w = _capture(_StubReader(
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
    ))
    assert snap_w.reviews_complete is True
    assert snap_w.reviews == ()
    assert snap_w.commit_shas == ()

    # 2. Stale approval on iter 1 (+10@A) while head is B binds commit_id=SHA_A (never head).
    snap_stale = _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    ))
    assert snap_stale.reviews_complete is True
    assert len(snap_stale.reviews) == 1
    assert snap_stale.reviews[0].commit_id == SHA_A
    assert snap_stale.reviews[0].state == "APPROVED"
    assert snap_stale.reviews[0].dismissed is False

    # 3. Reviews-only read (comments=False, resolved_comments=True) keeps comments_resolved gate unknown.
    snap_res = _capture(_StubReader(
        head=SHA_A,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    ), comments=False, resolved_comments=True)
    assert snap_res.reviews_complete is True
    assert snap_res.observation is not None
    comment_gate = next(g for g in snap_res.observation.gates if g.id == "comments_resolved")
    assert comment_gate.state == "unknown"


def test_ado_review_projection_fail_closed_edge_cases_and_reread_fence() -> None:
    # 1. A -> B -> A SHA reuse fails closed.
    assert _capture(_StubReader(
        head=SHA_A,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2), _iter_row(3, SHA_A, T3)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    )).reviews_complete is False

    # 2. Iteration ID gap (1, 3 missing 2) fails closed.
    assert _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(3, SHA_B, T2)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    )).reviews_complete is False

    # 3. Same-SHA retarget iteration after an earlier vote fails closed.
    assert _capture(_StubReader(
        head=SHA_A,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_A, T2, reason="retarget")],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    )).reviews_complete is False

    # 4. Contradictory history (+10 -> 0 in threads, yet standing +10) fails closed.
    assert _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 10)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE), _vote_thread(11, REVIEWER, 0, T2_VOTE1)],
    )).reviews_complete is False

    # 5. Silent reset/removal ON head emits DISMISSED@head; OFF head emits empty reviews.
    snap_sh = _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 0)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2)],
        threads=[_vote_thread(12, REVIEWER, 10, T2_VOTE1)],
    ))
    assert snap_sh.reviews_complete is True
    assert len(snap_sh.reviews) == 1
    assert snap_sh.reviews[0].dismissed is True and snap_sh.reviews[0].commit_id == SHA_B

    snap_so = _capture(_StubReader(
        head=SHA_B,
        reviewers=[_vote_row(REVIEWER, 0)],
        iterations=[_iter_row(1, SHA_A, T1), _iter_row(2, SHA_B, T2)],
        threads=[_vote_thread(10, REVIEWER, 10, T1_VOTE)],
    ))
    assert snap_so.reviews_complete is True and snap_so.reviews == ()

    # 6. Same-SHA retarget on final PR reread triggers transient retry.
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
