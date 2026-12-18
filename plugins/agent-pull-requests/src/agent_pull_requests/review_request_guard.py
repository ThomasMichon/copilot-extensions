"""Reviewer login normalization and duplicate same-head review-request guard.

Prevents ``agent-pull-requests nudge`` and ``update --reviewer`` from sending
``agent:<login>`` prefixes to forge APIs (HTTP 404 on Gitea) or posting
duplicate review requests when the requested reviewer already submitted a
non-dismissed review on the current head commit (which demotes official Gitea
approvals to ``official: false``).
"""

from __future__ import annotations

from typing import Any

GITHUB_CURRENT_HEAD_REVIEWS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      headRefOid
      reviews(last: 100) {
        nodes {
          state
          commit { oid }
          author { login }
        }
      }
    }
  }
}
"""

_GITEA_SUBMITTED_STATES = frozenset(
    {"APPROVED", "REQUEST_CHANGES", "CHANGES_REQUESTED", "COMMENT", "COMMENTED"}
)
_GITHUB_SUBMITTED_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED"})


def normalize_reviewer_login(reviewer: str) -> str:
    """Resolve configured reviewer specs (such as ``agent:<login>``) to a forge login."""
    cleaned = reviewer.strip()
    if cleaned.lower().startswith("agent:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    return cleaned


def reviewer_logins_match(candidate: str, target: str) -> bool:
    """Compare reviewer logins case-insensitively across ``agent:`` and ``[bot]`` forms."""
    left = normalize_reviewer_login(candidate).lower().removesuffix("[bot]")
    right = normalize_reviewer_login(target).lower().removesuffix("[bot]")
    return bool(left) and left == right


def no_reviewer_payload(repo: str, number: int, provider: str) -> dict[str, Any]:
    return {
        "repo": repo, "number": number, "supported": False, "requested": False,
        "reviewer": "", "detail": "no reviewer configured for repository", "provider": provider,
    }


def requested_review_payload(repo: str, number: int, reviewer: str, provider: str) -> dict[str, Any]:
    return {
        "repo": repo, "number": number, "supported": True, "requested": True,
        "reviewer": reviewer, "provider": provider,
    }


def _refusal_payload(
    *,
    repo: str,
    number: int,
    reviewer: str,
    head_sha: str,
    state: str,
    provider: str,
) -> dict[str, Any]:
    return {
        "repo": repo,
        "number": number,
        "supported": True,
        "requested": False,
        "already_reviewed": True,
        "reviewer": reviewer,
        "head_sha": head_sha,
        "existing_review_state": state,
        "detail": (
            f"refusing duplicate review request: {reviewer} already submitted "
            f"{state} on current head {head_sha[:12]}"
        ),
        "provider": provider,
    }


def gitea_duplicate_review_refusal(
    reviews: list[dict[str, Any]],
    *,
    repo: str,
    number: int,
    head_sha: str,
    reviewer: str,
) -> dict[str, Any] | None:
    """Return a refusal payload if *reviewer* already reviewed *head_sha* on Gitea."""
    if not head_sha:
        return None
    for rev in reviews:
        if rev.get("dismissed") or rev.get("stale"):
            continue
        commit_id = str(rev.get("commit_id") or "").strip()
        if not commit_id or commit_id.casefold() != head_sha.casefold():
            continue
        state = str(rev.get("state") or "").upper()
        if state not in _GITEA_SUBMITTED_STATES:
            continue
        user = rev.get("user") or {}
        actor = str(user.get("login") or "") if isinstance(user, dict) else ""
        if reviewer_logins_match(actor, reviewer):
            return _refusal_payload(
                repo=repo,
                number=number,
                reviewer=reviewer,
                head_sha=head_sha,
                state=state,
                provider="gitea",
            )
    return None


def github_duplicate_review_refusal(
    graphql_payload: dict[str, Any],
    *,
    repo: str,
    number: int,
    reviewer: str,
) -> dict[str, Any] | None:
    """Return a refusal payload if *reviewer* already reviewed the current head on GitHub."""
    root = graphql_payload.get("data") if isinstance(graphql_payload.get("data"), dict) else graphql_payload
    pr_node = ((root.get("repository") or {}).get("pullRequest")) or {}
    head_sha = str(pr_node.get("headRefOid") or "").strip()
    rev_nodes = ((pr_node.get("reviews") or {}).get("nodes")) or []
    if not head_sha or not isinstance(rev_nodes, list):
        return None
    for rev in rev_nodes:
        if not isinstance(rev, dict):
            continue
        state = str(rev.get("state") or "").upper()
        if state not in _GITHUB_SUBMITTED_STATES:
            continue
        commit_oid = str((rev.get("commit") or {}).get("oid") or "").strip()
        if not commit_oid or commit_oid.casefold() != head_sha.casefold():
            continue
        actor = str((rev.get("author") or {}).get("login") or "")
        if reviewer_logins_match(actor, reviewer):
            return _refusal_payload(
                repo=repo,
                number=number,
                reviewer=reviewer,
                head_sha=head_sha,
                state=state,
                provider="github",
            )
    return None
