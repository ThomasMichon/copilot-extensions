"""Self-merge PRs reviewed by Copilot read as approved for merge when the acting
Maintainer can bypass the only unmet required review (CODEOWNER) rule.

The provider-verified bypass evidence comes from ``self_merge_bypass_note``;
these tests cover the approval label layered on it and every veto it keeps.
"""

from __future__ import annotations

from typing import Any

import pytest

from agent_worktrees import pr_bar
from agent_worktrees import pr_contract as pc
from agent_worktrees import pr_state_cli
from agent_worktrees.pr_bypass_note import (
    BYPASS_APPROVAL_LABEL,
    apply_bypass_approval,
    bypass_ready,
    bypass_review_approval,
    print_bypass_approval,
    required_checks_pass,
)
from agent_worktrees.pr_occupancy import occupancy_from_readiness

HEAD = "h" * 40
OLD = "o" * 40
NOTE = "bypass verified"


def _flow(*, reviewer: str = "copilot", merge_actor: str = "submitter-direct") -> Any:
    return pc.classify_pr_flow(
        enabled=True, required=True, provider="github", reviewer=reviewer,
        merge_actor=merge_actor,
    )


def _review(*, rid: int = 1, state: str = "COMMENTED", commit: str = HEAD,
            user: str = "copilot-pull-request-reviewer[bot]",
            at: str = "2026-10-06T10:00:00Z") -> pc.Review:
    return pc.Review(id=rid, state=state, user=user, submitted_at=at, commit_id=commit)


def _snap(*, reviews: tuple[pc.Review, ...] | None = None, **fields: Any) -> pc.PRSnapshot:
    values: dict[str, Any] = {
        "pr_state": "open", "head_sha": HEAD, "author": "me", "mergeable": True,
        "checks_state": "success",
        "reviews": (_review(),) if reviews is None else reviews,
    }
    values.update(fields)
    return pc.PRSnapshot(**values)


def test_copilot_review_on_head_with_a_verified_bypass_is_approved() -> None:
    assert bypass_review_approval(_flow(), _snap(), NOTE) == BYPASS_APPROVAL_LABEL
    approved = _snap(reviews=(_review(state="APPROVED"),))
    assert bypass_review_approval(_flow(), approved, NOTE) == BYPASS_APPROVAL_LABEL


_HUMAN_ASKS = _review(rid=2, state="CHANGES_REQUESTED", user="human", at="2026-10-06T09:00:00Z")


@pytest.mark.parametrize("flow, snap, note", [
    (_flow(), _snap(), None),
    (_flow(merge_actor=""), _snap(), NOTE),
    (_flow(reviewer="some-human"), _snap(), NOTE),
    (_flow(), _snap(reviews=(_review(commit=OLD),)), NOTE),
    (_flow(), _snap(reviews=(_review(state="CHANGES_REQUESTED"),)), NOTE),
    (_flow(), _snap(reviews=(_review(), _HUMAN_ASKS)), NOTE),
    (_flow(), _snap(draft=True), NOTE),
    (_flow(), _snap(mergeable=False), NOTE),
    (_flow(), _snap(pr_state="closed"), NOTE),
    (_flow(), _snap(reviews=(_review(user="human"),)), NOTE),
], ids=["no-bypass-note", "not-self-merge", "human-reviewer", "stale-head",
        "copilot-asks-changes", "other-reviewer-asks", "draft", "conflict", "closed",
        "no-copilot-review"])
def test_approval_needs_every_piece_of_evidence(flow: Any, snap: pc.PRSnapshot,
                                                note: str | None) -> None:
    assert bypass_review_approval(flow, snap, note) is None


def _payload(checks_state: str = "success", **merge: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "operation": "direct", "verdict": "COMMENTED", "merge_state": "open",
        "mergeable": True, "conflict": False, "held": [], "wip": False, "eligible": False,
        "ready_for_direct_merge": False, "review_assessment_required": True,
    }
    block.update(merge)
    return {"checks_state": checks_state, "checks_complete": True, "merge": block}


def _passed() -> bool:
    return True


def test_copilot_approval_is_ready_to_merge_only_with_green_ci_and_mergeable() -> None:
    merge = apply_bypass_approval(_payload(), BYPASS_APPROVAL_LABEL, "APPROVED",
                                  _passed)["merge"]
    assert merge["approved_via_review_bypass"] and merge["ready_for_direct_merge"]
    assert merge["occupancy"] == "needs-merge"
    ready: dict[str, Any] = {"verdict": "APPROVED", "eligible": True,
                             "ready_for_direct_merge": True, "clear_to_merge": True}
    for payload in (_payload("pending"), _payload("failure"), _payload(mergeable=None),
                    _payload("pending", **ready), {**_payload(**ready), "checks_complete": False}):
        merge = apply_bypass_approval(payload, BYPASS_APPROVAL_LABEL, "APPROVED",
                                      _passed)["merge"]
        assert merge["approved_via_review_bypass"] and not merge["ready_for_direct_merge"]
        assert not merge["clear_to_merge"] and merge["occupancy"] != "needs-merge"


def test_a_commented_copilot_review_keeps_the_findings_assessment_gate() -> None:
    merge = apply_bypass_approval(_payload(), BYPASS_APPROVAL_LABEL, "COMMENTED")["merge"]
    assert merge["approved_via_review_bypass"] and not merge["ready_for_direct_merge"]
    assert merge["review_assessment_required"] and not merge["clear_to_merge"]
    assert merge["occupancy"] == "needs-review-assessment"


def test_a_stale_older_approval_does_not_mask_the_bypass_approval() -> None:
    payload = _payload(approval_stale=True, approval_stale_authorized=False)
    plain = occupancy_from_readiness(dict(payload["merge"]))
    merge = apply_bypass_approval(payload, BYPASS_APPROVAL_LABEL, "APPROVED", _passed)["merge"]
    assert merge["approval_stale"] and merge["occupancy"] == "needs-merge"
    assert plain["occupancy"] == "needs-review"


@pytest.mark.parametrize("probe", [None, lambda: False], ids=["no-probe", "unreported-check"])
def test_an_unproven_required_check_is_never_ready(probe: Any) -> None:
    merge = apply_bypass_approval(_payload(), BYPASS_APPROVAL_LABEL, "APPROVED", probe)["merge"]
    assert merge["approved_via_review_bypass"] and not merge["ready_for_direct_merge"]
    assert not merge["clear_to_merge"] and merge["occupancy"] != "needs-merge"


class _Probe:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.seen: dict[str, Any] = {}

    def pull_required_checks(self, repo: str, number: int, **gate: Any) -> bool:
        self.seen = {"repo": repo, "number": number, **gate}
        if isinstance(self.result, Exception):
            raise self.result
        return bool(self.result)


def test_required_checks_pass_is_fail_closed() -> None:
    probe = _Probe(True)
    assert required_checks_pass(probe, "o/r", 7, HEAD, hold_labels=("hold",))
    assert probe.seen == {"repo": "o/r", "number": 7, "expected_head_sha": HEAD,
                          "hold_labels": ("hold",)}
    assert not required_checks_pass(_Probe(False), "o/r", 7, HEAD)
    assert not required_checks_pass(_Probe(RuntimeError("gh down")), "o/r", 7, HEAD)
    assert not required_checks_pass(object(), "o/r", 7, HEAD)
    assert not required_checks_pass(_Probe(True), "o/r", 7, "")
    assert not required_checks_pass(_Probe(True), "o/r", None, HEAD)


@pytest.mark.parametrize("checks", ["pending", "failure"])
def test_an_earlier_approval_and_unfinished_ci_never_skip_the_assessment(checks: str) -> None:
    stale: dict[str, Any] = {"verdict": "APPROVED", "approval_stale": True,
                             "approval_stale_authorized": False, "eligible": True,
                             "ready_for_direct_merge": True, "clear_to_merge": True,
                             "review_assessment_required": False}
    commented = apply_bypass_approval(_payload(checks, **stale), BYPASS_APPROVAL_LABEL,
                                      "COMMENTED")["merge"]
    assert commented["occupancy"] == "needs-review-assessment"
    assert commented["review_assessment_required"] and not commented["clear_to_merge"]
    approved = apply_bypass_approval(_payload(checks, **stale), BYPASS_APPROVAL_LABEL,
                                     "APPROVED")["merge"]
    assert approved["occupancy"] not in ("needs-merge", "needs-consent")


@pytest.mark.parametrize("merge, expected", [
    ({"ready_for_direct_merge": True}, "NEXT -> agent-worktrees pr-merge owner/repo 7 --now"),
    ({"review_assessment_required": True}, "agent-worktrees pr bar owner/repo 7), then "
                                           "agent-worktrees pr-merge owner/repo 7 --now"),
])
def test_the_next_step_names_the_repository(merge: dict[str, Any], expected: str,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    print_bypass_approval({"approved_via_review_bypass": True, **merge}, "owner/repo", 7)
    assert expected in capsys.readouterr().err


@pytest.mark.parametrize("merge", [
    {"held": ["do-not-merge"]}, {"wip": True}, {"conflict": True},
    {"verdict": "CHANGES_REQUESTED"}, {"merge_state": "merged"},
])
def test_pr_watch_approval_never_overrides_a_veto(merge: dict[str, Any]) -> None:
    out = apply_bypass_approval(_payload(**merge), BYPASS_APPROVAL_LABEL)["merge"]
    assert "approved_via_review_bypass" not in out and not out["ready_for_direct_merge"]


def test_pr_watch_without_an_approval_is_unchanged() -> None:
    assert apply_bypass_approval(_payload(), None) == _payload()


_SELF_MERGE: dict[str, Any] = {
    "approval_required": True, "review_blocking": False, "hold_labels": ("do-not-merge",),
    "wip_title_prefixes": (), "review_bypass": True, "bypass_reviewer": "copilot",
}


def _bar_snap(*, review: dict[str, Any] | None = None, **fields: Any) -> pr_bar.Snapshot:
    values: dict[str, Any] = {
        "state": "OPEN", "head": HEAD, "head_after": HEAD, "author": "author",
        "mergeable": "MERGEABLE", "review_decision": "REVIEW_REQUIRED",
        "checks": [{"name": "ci", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        "reviews": [{"author": pr_bar.COPILOT_REVIEWER, "bot": True, "state": "COMMENTED",
                     "commit": HEAD, "body": "", "at": "2026-10-06T10:00:00Z", "id": 1,
                     **(review or {})}],
    }
    values.update(fields)
    return pr_bar.Snapshot(repo="owner/repo", number=7, **values)


def _merge_policy(snap: pr_bar.Snapshot, **policy: Any) -> pr_bar.Clause:
    bar = pr_bar.evaluate(snap, policy={**_SELF_MERGE, **policy})
    return {c.id: c for c in bar.clauses}["merge_policy"]


def test_the_bar_counts_a_bypassed_review_plus_copilot_on_head_as_approval() -> None:
    clause = _merge_policy(_bar_snap())
    assert clause.status == "met" and BYPASS_APPROVAL_LABEL in clause.evidence


@pytest.mark.parametrize("review, policy", [
    ({"commit": OLD}, {}),
    ({}, {"review_bypass": False}),
    ({}, {"bypass_reviewer": "someone"}),
    ({}, {"bypass_reviewer": ""}),
], ids=["stale-head", "no-bypass", "human-reviewer", "not-self-merge"])
def test_the_bar_needs_every_piece_of_evidence(review: dict[str, Any],
                                               policy: dict[str, Any]) -> None:
    assert _merge_policy(_bar_snap(review=review), **policy).status == "pending"


def test_the_bar_keeps_a_demoted_actor_waiting_for_a_person() -> None:
    assert _merge_policy(_bar_snap(), human_approval_required=True).status == "pending"


def test_the_bar_bypass_never_overrides_a_hold_or_change_request() -> None:
    assert _merge_policy(_bar_snap(labels=["do-not-merge"])).status == "failed"
    asks = _bar_snap(review={"state": "CHANGES_REQUESTED"})
    assert _merge_policy(asks).status == "failed"


@pytest.mark.parametrize("verdict, assess, expected", [
    ("COMMENTED", True, pc.PR_STATE_COMMENTED), ("COMMENTED", False, pc.PR_STATE_APPROVED),
    ("APPROVED", True, pc.PR_STATE_COMMENTED),
], ids=["commented", "copilot-approved", "earlier-approval"])
def test_pr_status_keeps_the_feedback_first_reminder_until_assessed(
        verdict: str, assess: bool, expected: str) -> None:
    live = {"verdict": verdict, "approved_via_review_bypass": True, "approval_stale": True,
            "review_assessment_required": assess}
    assert pr_state_cli._reminder_state({"has_pr": True}, live) == expected


@pytest.mark.parametrize("checks", ["pending", "failure"])
@pytest.mark.parametrize("consent_action", ["apply", "already"])
def test_blocked_ci_never_reads_as_consent_or_merge(checks: str, consent_action: str) -> None:
    payload = _payload(checks, operation="direct", consent_action=consent_action)
    merge = apply_bypass_approval(payload, BYPASS_APPROVAL_LABEL, "APPROVED")["merge"]
    assert merge["occupancy"] == "needs-ci"
    assert not merge["ready_for_direct_merge"] and "green CI" in merge["reason"]


@pytest.mark.parametrize("complete", [None, False])
def test_unknown_check_completeness_is_never_ready(complete: bool | None) -> None:
    payload = _payload()
    payload["checks_complete"] = complete
    merge = apply_bypass_approval(payload, BYPASS_APPROVAL_LABEL, "APPROVED")["merge"]
    assert not merge["ready_for_direct_merge"] and merge["occupancy"] != "needs-merge"


class _Obs:
    def __init__(self, satisfied: bool) -> None:
        self.satisfied = satisfied

    def to_dict(self) -> dict[str, Any]:
        return {"all_required_satisfied": self.satisfied}


class _Snap:
    def __init__(self, *, complete: Any = True, obs: Any = None) -> None:
        self.mergeable = True
        self.checks_state = "success"
        self.checks_complete = complete
        self.observation = obs


@pytest.mark.parametrize(
    ("snap", "ready"),
    [
        (_Snap(), True),
        (_Snap(obs=_Obs(True)), True),
        (_Snap(complete=None), False),
        (_Snap(obs=_Obs(False)), False),
    ],
)
def test_bypass_ready_needs_complete_ci_and_native_gates(snap: Any, ready: bool) -> None:
    assert bypass_ready(snap) is ready


class _Host:
    name = "github"

    def authority_endpoint(self, api_base: str) -> str:
        return "github.com"

    def _env(self, token: Any, host: str) -> dict[str, str]:
        return {}


@pytest.mark.parametrize("raises, expected", [(False, True), (True, False)])
def test_the_github_probe_reuses_the_merge_path_verifier(
        monkeypatch: pytest.MonkeyPatch, raises: bool, expected: bool) -> None:
    from agent_worktrees.providers import github_review_gate as gate
    from agent_worktrees.providers.github_required_checks import RequiredChecksError

    def verify(repo: str, number: int, **kwargs: Any) -> str:
        assert kwargs["expected_head_sha"] == HEAD
        if raises:
            raise RequiredChecksError("required check 'ci' never reported")
        return HEAD

    monkeypatch.setattr(gate, "verified_merge_head", verify)
    probe = gate.pull_required_checks(_Host(), "o/r", 7, expected_head_sha=HEAD,
                                      invoke=lambda argv, env: None)
    assert probe is expected
    assert required_checks_pass(_Host(), "o/r", 7, HEAD, hold_labels=()) is expected
    assert not gate.pull_required_checks(_Host(), "o/r", 7, expected_head_sha="",
                                         invoke=lambda argv, env: None)
