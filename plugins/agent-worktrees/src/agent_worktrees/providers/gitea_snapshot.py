"""Gitea snapshot acquisition under the provider's existing native read owner."""

from __future__ import annotations

from collections import deque
from datetime import datetime
import json
import re
from typing import Any

from ..pr_checks import ChecksReport
from ..pr_contract import PRSnapshot
from ..pr_review_policy import normalized_review_time
from .base import ProviderError
from .gitea_reviews import ReviewCollection
from .observation_credentials import (
    MAX_SNAPSHOT_REQUESTS, ObservationCredentialError, ObservationCredentials,
)

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_MAX_COMMIT_SHAS = 250
_COMMIT_PAGE_SIZE = 50
_MAX_COMMIT_PAGES = 5
_IGNORED_REVIEW_STATES = frozenset(("PENDING", "REQUEST_REVIEW"))
_COMMENT_REVIEW_STATES = frozenset(("COMMENT", "COMMENTED"))


def _unresolved_earlier_commits(reviews: tuple[Any, ...], head_sha: str) -> set[str]:
    """Return earlier reviewed commit SHAs still unresolved on ``head_sha`` for any reviewer."""
    if not _OID.fullmatch(head_sha):
        return set()
    by_user: dict[str, list[Any]] = {}
    for review in reviews:
        if review.dismissed or review.state in _IGNORED_REVIEW_STATES:
            continue
        user = (review.user or "").strip().casefold()
        by_user.setdefault(user, []).append(review)
    targets: set[str] = set()
    for user_reviews in by_user.values():
        earlier = [r for r in user_reviews if r.commit_id and r.commit_id != head_sha]
        if not earlier:
            continue
        decisive = [r for r in user_reviews if r.state not in _COMMENT_REVIEW_STATES]
        if decisive:
            parsed: list[tuple[datetime, int, Any]] = []
            unqualified = False
            for r in decisive:
                ts = normalized_review_time(r.submitted_at or "")
                if ts is None:
                    unqualified = True
                    break
                parsed.append((ts, r.id, r))
            if not unqualified:
                latest_decisive = max(parsed, key=lambda item: (item[0], item[1]))[2]
                if latest_decisive.commit_id == head_sha:
                    continue
        elif any(r.commit_id == head_sha for r in user_reviews):
            continue
        targets.update(r.commit_id for r in earlier if _OID.fullmatch(r.commit_id))
    return targets


def _walk_ancestors(parents_by_sha: dict[str, list[str]], head_sha: str) -> tuple[str, ...]:
    """Walk cryptographic parent links backward from ``head_sha``, retaining direct parents."""
    if head_sha not in parents_by_sha:
        return ()
    seen: set[str] = {head_sha}
    ancestors: list[str] = []
    queue: deque[str] = deque([head_sha])
    while queue and len(seen) < _MAX_COMMIT_SHAS:
        current = queue.popleft()
        for parent_sha in parents_by_sha.get(current, ()):
            if parent_sha not in seen:
                seen.add(parent_sha)
                ancestors.append(parent_sha)
                if parent_sha in parents_by_sha:
                    queue.append(parent_sha)
                if len(seen) >= _MAX_COMMIT_SHAS:
                    break
    if not ancestors:
        return ()
    return tuple([*reversed(ancestors), head_sha])


def _commit_ancestry(
    owner: Any, repo: str, number: int, head_sha: str, api_base: str, token: Any,
    *, targets: set[str] | None = None,
) -> tuple[str, ...]:
    """Derive strict parent-chain ancestors of ``head_sha`` from paginated Gitea PR commits.

    Walking cryptographic parent links backward from ``head_sha`` proves ancestry
    regardless of API sort order, retains direct parents even when already merged
    into the base branch, and never includes commits ahead of ``head_sha`` or
    orphaned by a force-push. Propagates ``ObservationCredentialError`` while
    degrading cleanly to ``()`` on ordinary provider/HTTP errors.
    """
    if not _OID.fullmatch(head_sha):
        return ()
    parents_by_sha: dict[str, list[str]] = {}
    for page in range(1, _MAX_COMMIT_PAGES + 1):
        try:
            status, body = owner._curl(
                "GET",
                owner._api(
                    api_base,
                    f"/repos/{repo}/pulls/{number}/commits?limit={_COMMIT_PAGE_SIZE}&page={page}",
                ),
                token,
            )
        except ObservationCredentialError:
            raise
        except ProviderError:
            return ()
        if status != 200:
            return ()
        try:
            items = json.loads(body)
        except json.JSONDecodeError:
            return ()
        if not isinstance(items, list):
            return ()
        if not items:
            break
        added = 0
        for entry in items:
            if not isinstance(entry, dict):
                return ()
            sha = entry.get("sha")
            if not isinstance(sha, str) or _OID.fullmatch(sha) is None:
                return ()
            raw_parents = entry.get("parents")
            if raw_parents is None:
                raw_parents = []
            elif not isinstance(raw_parents, list):
                return ()
            if sha not in parents_by_sha:
                added += 1
            parents_by_sha[sha] = [
                parent["sha"] for parent in raw_parents
                if isinstance(parent, dict)
                and isinstance(parent.get("sha"), str)
                and _OID.fullmatch(parent["sha"]) is not None
            ]
        if added == 0 or len(parents_by_sha) >= _MAX_COMMIT_SHAS:
            break
        if targets and head_sha in parents_by_sha:
            current = _walk_ancestors(parents_by_sha, head_sha)
            if current and targets <= set(current[:-1]):
                return current
    return _walk_ancestors(parents_by_sha, head_sha)


def snapshot(
    owner: Any, repo: str, number: int, *, api_base: str = "",
    token: Any = None, credential_source: Any = None,
) -> PRSnapshot:
    if credential_source is not None:
        if token is not None:
            raise ProviderError("explicit observation credentials cannot select a legacy token")
        token = ObservationCredentials(
            credential_source, provider="gitea",
            api_base=owner.authority_endpoint(api_base), repository=repo,
            max_requests=MAX_SNAPSHOT_REQUESTS,
        )
        from .gitea_observation_account import verify_account
        verify_account(owner, token)
    if not token:
        raise ProviderError(
            "Gitea provider needs a token to query a PR.", error_kind="no_token_configured",
        )
    status, body = owner._curl(
        "GET", owner._api(api_base, f"/repos/{repo}/pulls/{number}"), token,
    )
    if status != 200:
        raise ProviderError(
            f"Gitea PR #{number} snapshot failed (HTTP {status}).",
            transient=status in (0, 408, 429) or status >= 500,
            error_kind="transport_failure" if status == 0 else "",
        )
    try:
        pr = json.loads(body)
    except json.JSONDecodeError as error:
        raise ProviderError(
            "Gitea returned non-JSON PR payload.", error_kind="response_parse_failure",
        ) from error
    if not isinstance(pr, dict):
        raise ProviderError("Unexpected Gitea PR payload.", error_kind="response_parse_failure")
    head, base = pr.get("head") or {}, pr.get("base") or {}
    labels = tuple(
        str(label["name"]) for label in pr.get("labels") or []
        if isinstance(label, dict) and label.get("name")
    )
    mergeable = pr.get("mergeable")
    head_sha = str(head.get("sha", ""))
    reviews = owner._all_review_objs(repo, number, api_base, token)
    ancestry_targets = _unresolved_earlier_commits(tuple(reviews), head_sha)
    commit_shas = (
        _commit_ancestry(owner, repo, number, head_sha, api_base, token, targets=ancestry_targets)
        if ancestry_targets else ()
    )
    checks: ChecksReport | None = None
    if "_combined_status_state" in getattr(owner, "__dict__", {}):
        checks_state = owner._combined_status_state(repo, head_sha, api_base, token)
    else:
        checks = owner._combined_status_report(repo, head_sha, api_base, token)
        assert checks is not None
        checks_state = checks.state
    return PRSnapshot(
        pr_state=str(pr.get("state", "")) or "open", endpoint=owner.authority_endpoint(api_base),
        merged=bool(pr.get("merged", False)), head_sha=head_sha,
        base_ref=str(base.get("ref", "")), base_sha=str(base.get("sha") or ""),
        updated_at=str(pr.get("updated_at", "") or ""),
        reviews=tuple(reviews),
        reviews_complete=reviews.complete if isinstance(reviews, ReviewCollection) else None,
        author=str((pr.get("user") or {}).get("login", "")),
        mergeable=mergeable if isinstance(mergeable, bool) else None,
        checks_state=checks_state, checks_complete=checks.complete if checks is not None else None,
        check_failures=checks.failures if checks is not None else (),
        check_failures_omitted=checks.omitted if checks is not None else 0,
        labels=labels, title=str(pr.get("title", "")), draft=bool(pr.get("draft", False)),
        commit_shas=commit_shas,
    )
