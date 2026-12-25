"""Regression tests for ignoring rate-limited and unavailable Copilot placeholder reviews."""

from __future__ import annotations

from typing import Any

import pytest

from agent_worktrees import pr_bar

HEAD = "a" * 40
OLD = "b" * 40
COPILOT = pr_bar.COPILOT_REVIEWER

APPROVED_BODY = (
    "<!-- ccr-overview-v2 -->\n\n### \U0001f7e2 Approved\n\nLooks right.\n\n"
    "**0 open findings**"
)
CHANGES_BODY = (
    "### \U0001f7e1 Changes recommended\n\n"
    "<details open>\n<summary><strong>2 open findings</strong></summary>\n</details>\n\n"
    "<details>\n<summary><strong>Previously missed (1)</strong></summary>\n</details>"
)
RATE_LIMITED_BODY = (
    "Copilot was unable to review this pull request due to rate limiting. "
    "Please try again later. "
    "See [Usage limits for GitHub Copilot](https://docs.github.com/en/copilot/concepts/rate-limits) "
    "for details."
)
ERROR_PLACEHOLDER_BODY = (
    "Copilot encountered an error and was unable to review this pull request. "
    "You can try again by re-requesting a review."
)

NO_APPROVAL: dict[str, Any] = {
    "approval_required": False,
    "hold_labels": ("do-not-merge",),
    "wip_title_prefixes": ("wip:",),
    "review_blocking": True,
}


def _review(
    *,
    author: str = COPILOT,
    bot: bool = True,
    state: str = "COMMENTED",
    commit: str = HEAD,
    body: str = APPROVED_BODY,
    at: str = "2026-10-06T10:00:00Z",
    rid: int | None = 1,
) -> dict[str, Any]:
    return {
        "id": rid,
        "author": author,
        "bot": bot,
        "state": state,
        "commit": commit,
        "body": body,
        "at": at,
    }


def _snap(
    reviews: list[dict[str, Any]],
    *,
    threads: list[dict[str, Any]] | None = None,
    review_decision: str = "",
) -> pr_bar.Snapshot:
    return pr_bar.Snapshot(
        repo="owner/repo",
        number=7,
        state="OPEN",
        head=HEAD,
        head_after=HEAD,
        author="author",
        mergeable="MERGEABLE",
        review_decision=review_decision,
        checks=[{"name": "tests", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        reviews=reviews,
        threads=threads or [],
    )


def _clauses(bar: pr_bar.Bar) -> dict[str, pr_bar.Clause]:
    return {clause.id: clause for clause in bar.clauses}


@pytest.mark.parametrize(
    "body",
    [
        RATE_LIMITED_BODY,
        "Copilot was unable to review this pull request due to rate limiting. Please try again later.",
        "Copilot was unable to review this pull request due to rate limiting.\n\nPlease try again later.",
        "Copilot was unable to review this pull request due to rate limiting. "
        "Please try again later. "
        "See [Rate limits](https://docs.github.com/copilot/concepts/rate-limits) for details.",
        ERROR_PLACEHOLDER_BODY,
        "Copilot encountered an error and was unable to review this pull request.",
    ],
)
def test_copilot_placeholder_review_on_head_is_pending_not_met(body: str) -> None:
    bar = pr_bar.evaluate(
        _snap([_review(body=body)]),
        now="2026-10-06T12:00:00+00:00",
        policy=NO_APPROVAL,
    )
    clauses = _clauses(bar)
    assert clauses["review_on_head"].status == "pending"
    assert "placeholder review ignored" in clauses["review_on_head"].evidence
    assert "request a new review" in clauses["review_on_head"].evidence
    assert clauses["review_findings_zero"].status == "pending"
    assert bar.verdict == "pending"


def test_copilot_placeholder_on_head_after_older_review_stays_pending() -> None:
    old = _review(commit=OLD, at="2026-10-06T09:00:00Z", rid=1)
    placeholder = _review(commit=HEAD, body=RATE_LIMITED_BODY, at="2026-10-06T10:00:00Z", rid=2)
    bar = pr_bar.evaluate(
        _snap([old, placeholder]),
        now="2026-10-06T12:00:00+00:00",
        policy=NO_APPROVAL,
    )
    clauses = _clauses(bar)
    assert clauses["review_on_head"].status == "pending"
    assert OLD[:9] in clauses["review_on_head"].evidence
    assert "placeholder review ignored" in clauses["review_on_head"].evidence
    assert clauses["review_findings_zero"].status == "pending"
    assert bar.verdict == "pending"


@pytest.mark.parametrize("state", ["COMMENTED", "APPROVED"])
def test_copilot_placeholder_does_not_satisfy_bypass_merge_policy(state: str) -> None:
    policy: dict[str, Any] = {
        **NO_APPROVAL,
        "approval_required": True,
        "review_blocking": False,
        "review_bypass": True,
        "bypass_reviewer": "copilot",
    }
    bar = pr_bar.evaluate(
        _snap([_review(state=state, body=RATE_LIMITED_BODY)], review_decision="REVIEW_REQUIRED"),
        now="2026-10-06T12:00:00+00:00",
        policy=policy,
    )
    clauses = _clauses(bar)
    assert clauses["review_on_head"].status == "pending"
    assert clauses["merge_policy"].status == "pending"
    assert bar.verdict == "pending"


def test_real_copilot_review_after_or_before_placeholder_on_same_head_stands() -> None:
    placeholder = _review(body=RATE_LIMITED_BODY, at="2026-10-06T09:00:00Z", rid=1)
    completed = _review(body=APPROVED_BODY, at="2026-10-06T10:00:00Z", rid=2)
    bar_after = pr_bar.evaluate(
        _snap([placeholder, completed]),
        now="2026-10-06T12:00:00+00:00",
        policy=NO_APPROVAL,
    )
    assert bar_after.verdict == "met"

    # A later failed re-request on the same head must not hide earlier real findings.
    findings = _review(body=CHANGES_BODY, at="2026-10-06T09:00:00Z", rid=1)
    retry_placeholder = _review(body=RATE_LIMITED_BODY, at="2026-10-06T10:00:00Z", rid=2)
    bar_before = pr_bar.evaluate(
        _snap(
            [findings, retry_placeholder],
            threads=[
                {"resolved": False, "outdated": False, "path": "a.py", "author": COPILOT},
                {"resolved": False, "outdated": False, "path": "b.py", "author": COPILOT},
            ],
        ),
        now="2026-10-06T12:00:00+00:00",
        policy=NO_APPROVAL,
    )
    clauses = _clauses(bar_before)
    assert clauses["review_on_head"].status == "met"
    assert clauses["review_findings_zero"].status == "failed"


def test_non_placeholder_reviews_are_not_ignored() -> None:
    quoted = APPROVED_BODY + "\n\nQuoted notice: " + RATE_LIMITED_BODY
    bar_quoted = pr_bar.evaluate(
        _snap([_review(body=quoted)]),
        now="2026-10-06T12:00:00+00:00",
        policy=NO_APPROVAL,
    )
    assert bar_quoted.verdict == "met"

    human = _review(author="alice", bot=False, body=RATE_LIMITED_BODY)
    bar_human = pr_bar.evaluate(
        _snap([human]),
        reviewer="alice",
        now="2026-10-06T12:00:00+00:00",
        policy=NO_APPROVAL,
    )
    assert _clauses(bar_human)["review_on_head"].status == "met"

    blocking = _review(state="CHANGES_REQUESTED", body=RATE_LIMITED_BODY)
    bar_blocking = pr_bar.evaluate(
        _snap([blocking]),
        now="2026-10-06T12:00:00+00:00",
        policy=NO_APPROVAL,
    )
    clauses = _clauses(bar_blocking)
    assert clauses["review_on_head"].status == "met"
    assert clauses["merge_policy"].status == "failed"


@pytest.mark.parametrize("login", ["copilot", "Copilot", "copilot-pull-request-reviewer[bot]"])
def test_copilot_login_aliases_are_recognized_for_placeholder_filtering(login: str) -> None:
    bar = pr_bar.evaluate(
        _snap([_review(author=login, body=RATE_LIMITED_BODY)]),
        now="2026-10-06T12:00:00+00:00",
        policy=NO_APPROVAL,
    )
    clauses = _clauses(bar)
    assert clauses["review_on_head"].status == "pending"
    assert "placeholder review ignored" in clauses["review_on_head"].evidence
    assert clauses["human_reviews_answered"].status == "met"
