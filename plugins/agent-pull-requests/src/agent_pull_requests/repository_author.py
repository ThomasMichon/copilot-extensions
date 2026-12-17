"""Cache-only author next action for one observed pull request."""

from __future__ import annotations

from typing import Any

from .repository_activity import ReviewEvidence, review_evidence

_CHANGES = frozenset(("REQUEST_CHANGES", "CHANGES_REQUESTED"))
_IGNORED = frozenset(("PENDING", "REQUEST_REVIEW"))
_COMMENTS = frozenset(("COMMENT", "COMMENTED"))
Standing = tuple[ReviewEvidence, dict[str, Any]]


def _latest(
    reviews: list[dict[str, Any]], author: str, observed_at: int,
) -> dict[str, Standing] | None:
    """Latest qualified standing verdict per reviewer, or ``None`` for unqualified evidence."""
    latest: dict[str, Standing] = {}
    for row in reviews:
        if not isinstance(row, dict):
            return None
        user, state = row.get("user"), row.get("state")
        if not isinstance(state, str):
            return None
        if state in _IGNORED | _COMMENTS or row.get("dismissed") is True or (
            isinstance(user, str) and user.casefold() == author.casefold()
        ):
            continue
        evidence = review_evidence(row, observed_at)
        if evidence is None:
            return None
        if not isinstance(user, str):
            return None
        key = user.casefold()
        if key not in latest or (evidence.submitted_at, evidence.review_id) > (
            latest[key][0].submitted_at, latest[key][0].review_id,
        ):
            latest[key] = (evidence, row)
    return latest


def _result(action: str, reason: str, *, actor: Any, evidence: list[Standing] | None = None,
            ) -> dict[str, Any]:
    return {
        "action": action, "reason": reason, "actor": actor, "actor_role": "author",
        "evidence": [{name: row[name] for name in ("id", "user", "state", "commit_id")}
                     for _evidence, row in sorted(evidence or (), key=lambda item: (
                         item[1]["user"].casefold(), item[0].review_id))],
    }


def next_action(pull: dict[str, Any], *, now: int, max_age_seconds: int) -> dict[str, Any]:
    """Derive the author's single next step from cached facts; never guess missing evidence."""
    facts, activity, observed_at = pull.get("facts"), pull.get("activity"), pull.get("observed_at")
    if not isinstance(facts, dict):
        return _result("unknown", "facts-unavailable", actor=None)
    if pull.get("error"):
        # The retained facts predate a failed refresh; do not act on them.
        return _result("unknown", "observation-error", actor=None)
    if type(observed_at) is not int or not 0 <= now - observed_at < max_age_seconds:
        # Expired or future-dated observations are not current evidence.
        return _result("unknown", "observation-stale", actor=None)
    author = facts.get("author") if isinstance(facts.get("author"), str) and facts["author"].strip() else None
    if facts.get("merged") is True:
        return _result("none", "merged", actor=author)
    if facts.get("pr_state") == "closed":
        return _result("none", "closed-unmerged", actor=author)
    if author is None:
        return _result("unknown", "author-unavailable", actor=None)
    if facts.get("mergeable") is False:
        return _result("rebase", "conflict", actor=author)
    if facts.get("draft") is True:
        return _result("mark_ready", "draft", actor=author)
    reviews = facts.get("reviews")
    if facts.get("reviews_complete") is not True or not isinstance(activity, dict) or not isinstance(
        reviews, list,
    ):
        return _result("unknown", "reviews-incomplete", actor=author)
    latest = _latest(reviews, author, observed_at)
    if latest is None:
        return _result("unknown", "review-evidence-unavailable", actor=author)
    head = facts.get("head_sha")
    if not isinstance(head, str) or not head:
        return _result("unknown", "head-unavailable", actor=author)
    standing = list(latest.values())
    earlier = [item for item in standing if item[1]["commit_id"] != head]
    # A different commit alone does not prove the review predates the cached
    # head; require the cache to have observed it before this candidate.
    candidates = activity.get("candidate_reviews")
    if earlier:
        if not isinstance(candidates, (list, tuple, set, frozenset)):
            return _result("unknown", "review-order-unknown", actor=author)
        if any(item[0].signature not in candidates for item in earlier):
            return _result("unknown", "review-order-unknown", actor=author)
    changes = [item for item in standing if item[1]["state"] in _CHANGES]
    current = [item for item in changes if item[1]["commit_id"] == head]
    if current:
        return _result("address_review", "changes-requested-on-head", actor=author, evidence=current)
    if changes:
        return _result("re_request_review", "changes-requested-on-earlier-head", actor=author,
                       evidence=changes)
    if facts.get("checks_state") == "failure" or facts.get("check_failures"):
        return _result("fix_checks", "checks-failed", actor=author)
    approved = [item for item in standing if item[1]["state"] == "APPROVED" and item[1]["commit_id"] == head]
    if not approved:
        return _result("await_review", "approval-on-earlier-head" if earlier else "no-verdict",
                       actor=author, evidence=earlier)
    if facts.get("checks_complete") is not True or facts.get("checks_state") == "pending":
        return _result("await_checks", "checks-pending", actor=author, evidence=approved)
    if facts.get("checks_state") != "success":
        return _result("unknown", "checks-state-unknown", actor=author, evidence=approved)
    if facts.get("provider") == "azure-devops":
        # ADO checks_state summarizes build/status policies only; it does not prove
        # minimum-approver, required-group, or comment-resolution gates.
        return _result("unknown", "ado-policy-gates-unverified", actor=author, evidence=approved)
    return _result("merge_consent", "approved-on-head", actor=author, evidence=approved)
