"""Read-only operator audit over the admitted repository cache."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests.repository_subscriptions import contract
from test_repository_reviewer import HEAD, OLD, observe, request, setup, verdict


def test_audit_reports_inventory_and_own_registrations_without_raw_ids(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    store, identity, registry = selected[1], selected[2], selected[-1]
    observe(selected)
    mine = registry.execute(identity.key, "consumer", "subscribe",
                            {"request_id": "mine", "ttl": 60}, expires_at=10000)
    registry.execute(identity.key, "other", "subscribe",
                     {"request_id": "theirs", "ttl": 60}, expires_at=10000)
    before = store.path.read_bytes()

    result = request(selected, "audit")

    assert store.path.read_bytes() == before
    assert result["protocol"] == "agent-pull-requests.repository-audit/v1"
    assert result["inventory"]["outcome"] == "complete" and result["members"] == 1
    assert result["pull"] is None
    assert result["foreign_registrations"] == {"active": 1}
    [own] = result["registrations"]
    assert own["status"] == "active" and own["gap"] is False and own["pending"] == 0
    text = json.dumps(result)
    assert mine["subscription"]["registration_id"] not in text
    assert "mine" not in text and "theirs" not in text and "other" not in text


def test_audit_pull_record_and_reviewer_conclusion(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    observe(selected, members=(7, 8))
    observe(selected, number=8, members=(7, 8), reviews=[verdict(commit_id=HEAD)])

    pending = request(selected, "audit", number=7, reviewer="reviewer")
    pull = pending["pull"]
    assert pull["outcome"] == "observed" and pull["member"] is True
    assert pull["facts"]["head_sha"] == HEAD and pull["facts"]["author"] == "author"
    assert pull["causes"]["candidate"]["since"] == 1000 and pull["causes"]["conflict"] is None
    [action] = pending["reviewer"]["next_actions"]
    assert (action["pr"], action["action"], action["actor_role"]) == (7, "initial_verdict", "reviewer")

    reviewed = request(selected, "audit", number=8, reviewer="reviewer")
    assert reviewed["pull"]["facts"]["reviews"] == [{
        "user": "reviewer", "state": "APPROVED", "commit_id": HEAD,
        "submitted_at": "1970-01-01T00:01:00Z", "dismissed": False,
    }]
    assert reviewed["reviewer"]["next_actions"] == []
    assert OLD not in json.dumps(reviewed)

    assert request(selected, "audit", number=99)["pull"] == {"number": 99, "outcome": "not_observed"}


def test_audit_refuses_reviewer_without_activity_or_number(tmp_path: Path) -> None:
    plain = setup(tmp_path / "plain", activity=False)
    observe(plain)
    assert request(plain, "audit", number=7)["pull"]["causes"] is None
    with pytest.raises(ValueError, match="selected activity"):
        request(plain, "audit", number=7, reviewer="reviewer")
    active = setup(tmp_path / "active")
    with pytest.raises(ValueError, match="pull number"):
        request(active, "audit", reviewer="reviewer")
    with pytest.raises(ValueError, match="invalid repository request fields"):
        request(active, "audit", after=1)


def test_contract_declares_audit_capability() -> None:
    assert contract()["audit"] == {
        "protocol": "agent-pull-requests.repository-audit/v1", "operation": "audit",
        "forge_reads": False, "effects": "none",
        "registrations": "own-consumer-opaque;foreign-counts", "response_bytes": 1_048_576,
        "perspectives": ["author", "reviewer"],
    }


def test_audit_inactive_registrations_count_only_deliverable_pending(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    observe(selected, members=(7, 8))
    observe(selected, number=8, members=(7, 8))
    registry = selected[-1]
    rows: dict[str, dict[str, Any]] = {}
    for name in ("cancelled", "expired"):
        row = registry.execute(selected[2].key, "consumer", "subscribe",
                               {"request_id": name, "ttl": 1, "after": 0}, expires_at=10000)
        registration = {"registration_id": row["subscription"]["registration_id"]}
        event = registry.execute(selected[2].key, "consumer", "events",
                                 registration | {"limit": 1}, expires_at=10000)["events"][0]
        registry.execute(selected[2].key, "consumer", "acknowledge",
                         registration | {"event_id": event["event_id"]}, expires_at=10000)
        rows[name] = registration
    registry.execute(selected[2].key, "consumer", "cancel", rows["cancelled"], expires_at=10000)
    selected[0][0] = 1002

    registrations = request(selected, "audit")["registrations"]

    assert sorted(row["status"] for row in registrations) == ["cancelled", "expired"]
    assert all(row["pending"] == 0 for row in registrations)


def test_audit_builds_the_reviewer_projection_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests import attention
    selected = setup(tmp_path)
    members = tuple(range(1, 41))
    for number in members:
        observe(selected, number=number, members=members)
    calls: list[int] = []
    rank = attention.rank

    def counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return rank(*args, **kwargs)

    monkeypatch.setattr(attention, "rank", counted)

    result = request(selected, "audit", number=40, reviewer="reviewer")

    assert len(calls) == 1
    assert [row["pr"] for row in result["reviewer"]["next_actions"]] == [40]


def _author(selected: Any, before: list[dict[str, Any]] | None = None, **changes: Any) -> dict[str, Any]:
    if before is not None:
        observe(selected, head_sha=OLD, reviews=before)
    observe(selected, **changes)
    result: dict[str, Any] = request(selected, "audit", number=7)["pull"]["perspectives"]["author"]
    return result


CHANGES_OLD = verdict(state="CHANGES_REQUESTED")
CHANGES_HEAD = verdict(state="REQUEST_CHANGES", commit_id=HEAD)
APPROVED_HEAD = verdict(id=10, commit_id=HEAD, submitted_at="1970-01-01T00:01:30Z")
GREEN: dict[str, Any] = {"checks_state": "success", "checks_complete": True}


@pytest.mark.parametrize(("before", "changes", "action", "reason"), [
    (None, {}, "await_review", "no-verdict"),
    (None, {"merged": True, "pr_state": "closed"}, "none", "merged"),
    (None, {"pr_state": "closed"}, "none", "closed-unmerged"),
    (None, {"mergeable": False}, "rebase", "conflict"),
    (None, {"draft": True}, "mark_ready", "draft"),
    (None, {"reviews_complete": False}, "unknown", "reviews-incomplete"),
    (None, {"author": " "}, "unknown", "author-unavailable"),
    (None, {"reviews": [CHANGES_HEAD]}, "address_review", "changes-requested-on-head"),
    ([CHANGES_OLD], {"reviews": [CHANGES_OLD]}, "re_request_review", "changes-requested-on-earlier-head"),
    ([verdict()], {"reviews": [verdict()]}, "await_review", "approval-on-earlier-head"),
    (None, {"reviews": [CHANGES_OLD]}, "unknown", "review-order-unknown"),
    (None, {"reviews": [APPROVED_HEAD], "checks_state": "pending"}, "await_checks", "checks-pending"),
    (None, {"reviews": [APPROVED_HEAD], "checks_state": "failure"}, "fix_checks", "checks-failed"),
    (None, {"reviews": [APPROVED_HEAD], **GREEN}, "merge_consent", "approved-on-head"),
    (None, {"reviews": [CHANGES_HEAD, APPROVED_HEAD, verdict(id=11, state="COMMENT", commit_id=HEAD,
                                                             submitted_at="1970-01-01T00:01:40Z")],
            **GREEN}, "merge_consent", "approved-on-head"),
    # A later change request with sub-second precision must win over an
    # earlier approval even though it sorts lower as a raw string.
    (None, {"reviews": [verdict(id=10, commit_id=HEAD, submitted_at="1970-01-01T00:01:00Z"),
                        verdict(id=11, state="REQUEST_CHANGES", commit_id=HEAD,
                                submitted_at="1970-01-01T00:01:00.500Z")], **GREEN},
     "address_review", "changes-requested-on-head"),
    (None, {"reviews": [verdict(state="REQUEST_CHANGES", commit_id=HEAD, dismissed=True)]},
     "await_review", "no-verdict"),
    (None, {"reviews": [verdict(commit_id=HEAD, dismissed=None)], **GREEN},
     "unknown", "review-evidence-unavailable"),
    (None, {"reviews": [verdict(state="REQUEST_CHANGES", commit_id=None)]},
     "unknown", "review-evidence-unavailable"),
    (None, {"reviews": [verdict(commit_id=HEAD, submitted_at="")], **GREEN},
     "unknown", "review-evidence-unavailable"),
    (None, {"reviews": [verdict(submitted_at=None)]}, "unknown", "review-evidence-unavailable"),
    (None, {"reviews": [APPROVED_HEAD, verdict(id=11, state="COMMENT", commit_id=None),
                        verdict(id=12, user="author", commit_id=None, submitted_at=None)], **GREEN},
     "merge_consent", "approved-on-head"),
])
def test_audit_author_next_action(
    tmp_path: Path, before: list[dict[str, Any]] | None, changes: dict[str, Any], action: str, reason: str,
) -> None:
    result = _author(setup(tmp_path), before, **changes)
    assert (result["action"], result["reason"], result["actor_role"]) == (action, reason, "author")


def test_audit_author_cites_review_evidence_and_ignores_self_review(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    result = _author(selected, reviews=[CHANGES_HEAD, verdict(id=12, user="author", commit_id=HEAD)])
    assert result["actor"] == "author"
    assert result["evidence"] == [
        {"id": 9, "user": "reviewer", "state": "REQUEST_CHANGES", "commit_id": HEAD},
    ]
    plain = setup(tmp_path / "plain", activity=False)
    assert _author(plain)["reason"] == "reviews-incomplete"


def test_audit_author_refuses_facts_retained_across_a_failed_refresh(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    assert _author(selected, reviews=[APPROVED_HEAD], **GREEN)["action"] == "merge_consent"
    identity, projection = selected[2], selected[3]
    projection.apply_facts(
        {identity.key: {"outcome": "complete", "numbers": [7], "pages": 1, "error": ""}},
        {(identity.key, identity.repo, 7): None}, expires_at=10000,
    )
    result = request(selected, "audit", number=7)["pull"]
    assert result["error"] == "snapshot_unavailable"
    author = result["perspectives"]["author"]
    assert (author["action"], author["reason"]) == ("unknown", "observation-error")


def test_audit_author_refuses_expired_or_future_observations(tmp_path: Path) -> None:
    selected = setup(tmp_path)
    now = selected[0]
    observe(selected, reviews=[APPROVED_HEAD], **GREEN)
    assert request(selected, "audit", number=7)["pull"]["perspectives"]["author"]["action"] == "merge_consent"
    for clock in (now[0] + 1800, now[0] - 1):
        now[0] = clock
        result = request(selected, "audit", number=7)["pull"]["perspectives"]["author"]
        assert (result["action"], result["reason"]) == ("unknown", "observation-stale")
    now[0] = 2800
    assert request(selected, "audit", number=7, max_age_seconds=3600)["pull"]["perspectives"]["author"]["action"] == (
        "merge_consent")


def _cached(**facts: Any) -> dict[str, Any]:
    base = {"author": "author", "merged": False, "pr_state": "open", "mergeable": True, "draft": False,
            "reviews_complete": True, "head_sha": HEAD, "reviews": [], **GREEN}
    return {"facts": {**base, **facts}, "activity": {}, "observed_at": 100, "error": ""}


@pytest.mark.parametrize(("pull", "reason"), [
    (_cached(reviews=[{"id": 9, "commit_id": HEAD}]), "review-evidence-unavailable"),
    (_cached(reviews=[verdict(user=None)]), "review-evidence-unavailable"),
    (_cached(reviews=["malformed"]), "review-evidence-unavailable"),
    (_cached(reviews=[verdict(state=["APPROVED"])]), "review-evidence-unavailable"),
    (_cached(reviews=[verdict()]), "review-order-unknown"),
])
def test_author_degrades_malformed_cache_rows_to_unknown(pull: dict[str, Any], reason: str) -> None:
    from agent_pull_requests.repository_author import next_action

    result = next_action(pull, now=100, max_age_seconds=1800)
    assert (result["action"], result["reason"]) == ("unknown", reason)


def _bare(**facts: Any) -> dict[str, Any]:
    pull = _cached(**{"reviews": [APPROVED_HEAD], **facts})
    for name in [name for name, value in facts.items() if value is None]:
        del pull["facts"][name]
    return pull


@pytest.mark.parametrize(("pull", "action", "reason"), [
    (_bare(), "merge_consent", "approved-on-head"),
    (_bare(checks_complete=None), "await_checks", "checks-pending"),
    (_bare(head_sha=None), "unknown", "head-unavailable"),
    (_bare(checks_state=None), "unknown", "checks-state-unknown"),
    (_bare(checks_state=""), "unknown", "checks-state-unknown"),
    (_bare(reviews=None), "unknown", "reviews-incomplete"),
    (_bare(merged=None, draft=None, mergeable=None, pr_state=None), "merge_consent", "approved-on-head"),
    ({"observed_at": 100}, "unknown", "facts-unavailable"),
    ({**_bare(), "observed_at": "100"}, "unknown", "observation-stale"),
])
def test_author_tolerates_absent_cached_fields(pull: dict[str, Any], action: str, reason: str) -> None:
    from agent_pull_requests.repository_author import next_action

    result = next_action(pull, now=100, max_age_seconds=1800)
    assert (result["action"], result["reason"]) == (action, reason)
