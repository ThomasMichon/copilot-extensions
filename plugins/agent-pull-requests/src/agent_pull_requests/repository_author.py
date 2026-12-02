"""Cache-only author next action for one observed pull request."""

from __future__ import annotations

from typing import Any

_CHANGES = frozenset(("REQUEST_CHANGES", "CHANGES_REQUESTED"))
_IGNORED = frozenset(("PENDING", "REQUEST_REVIEW", "COMMENT", "COMMENTED"))


def _latest(reviews: list[dict[str, Any]]) -> dict[str, dict[str, Any]] | None:
    """Latest standing verdict per reviewer, or ``None`` when order is unknowable."""
    latest: dict[str, dict[str, Any]] = {}
    for row in reviews:
        if row["state"] in _IGNORED or row.get("dismissed") is True:
            continue
        user = row["user"]
        if not isinstance(user, str) or not user.strip() or row.get("submitted_at") is None:
            return None
        key = user.casefold()
        if key not in latest or (row["submitted_at"], row["id"] or 0) > (
            latest[key]["submitted_at"], latest[key]["id"] or 0,
        ):
            latest[key] = row
    return latest


def _result(action: str, reason: str, *, actor: Any, evidence: list[dict[str, Any]] | None = None,
            ) -> dict[str, Any]:
    return {
        "action": action, "reason": reason, "actor": actor, "actor_role": "author",
        "evidence": evidence or [],
    }


def next_action(facts: dict[str, Any] | None) -> dict[str, Any]:
    """Derive the author's single next step from cached facts; never guess missing evidence."""
    if facts is None:
        return _result("unknown", "facts-unavailable", actor=None)
    author = facts["author"] if isinstance(facts["author"], str) and facts["author"].strip() else None
    if facts["merged"]:
        return _result("none", "merged", actor=author)
    if facts["pr_state"] == "closed":
        return _result("none", "closed-unmerged", actor=author)
    if author is None:
        return _result("unknown", "author-unavailable", actor=None)
    if facts["mergeable"] is False:
        return _result("rebase", "conflict", actor=author)
    if facts["draft"]:
        return _result("mark_ready", "draft", actor=author)
    if facts.get("reviews_complete") is not True:
        return _result("unknown", "reviews-incomplete", actor=author)
    latest = _latest([row for row in facts["reviews"]
                      if not isinstance(row["user"], str) or row["user"].casefold() != author.casefold()])
    if latest is None:
        return _result("unknown", "review-order-unknown", actor=author)
    head = facts["head_sha"]

    def cite(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{name: row[name] for name in ("id", "user", "state", "commit_id")}
                for row in sorted(rows, key=lambda row: (row["user"].casefold(), row["id"] or 0))]

    changes = [row for row in latest.values() if row["state"] in _CHANGES]
    current = [row for row in changes if row["commit_id"] == head]
    if current:
        return _result("address_review", "changes-requested-on-head", actor=author, evidence=cite(current))
    if changes:
        return _result("re_request_review", "changes-requested-on-earlier-head", actor=author,
                       evidence=cite(changes))
    if facts["checks_state"] == "failure" or facts["check_failures"]:
        return _result("fix_checks", "checks-failed", actor=author)
    approved = [row for row in latest.values() if row["state"] == "APPROVED" and row["commit_id"] == head]
    if not approved:
        stale = [row for row in latest.values() if row["state"] == "APPROVED"]
        return _result("await_review", "approval-on-earlier-head" if stale else "no-verdict",
                       actor=author, evidence=cite(stale))
    if facts["checks_complete"] is not True or facts["checks_state"] == "pending":
        return _result("await_checks", "checks-pending", actor=author, evidence=cite(approved))
    return _result("merge_consent", "approved-on-head", actor=author, evidence=cite(approved))
