"""Gitea snapshot acquisition under the provider's existing native read owner."""

from __future__ import annotations

from collections import deque
import json
import re
from typing import Any

from ..pr_contract import PRSnapshot
from .base import ProviderError
from .gitea_reviews import ReviewCollection
from .observation_credentials import MAX_SNAPSHOT_REQUESTS, ObservationCredentials

_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_MAX_COMMIT_SHAS = 250
_IGNORED_REVIEW_STATES = frozenset(("PENDING", "REQUEST_REVIEW"))
_COMMENT_REVIEW_STATES = frozenset(("COMMENT", "COMMENTED"))


def _needs_commit_ancestry(reviews: tuple[Any, ...], head_sha: str) -> bool:
    """True only when some reviewer has an earlier-commit review unresolved on ``head_sha``."""
    if not _OID.fullmatch(head_sha):
        return False
    by_user: dict[str, list[Any]] = {}
    for review in reviews:
        if review.dismissed or review.state in _IGNORED_REVIEW_STATES:
            continue
        user = (review.user or "").strip().casefold()
        by_user.setdefault(user, []).append(review)
    for user_reviews in by_user.values():
        earlier = [r for r in user_reviews if r.commit_id and r.commit_id != head_sha]
        if not earlier:
            continue
        decisive = [r for r in user_reviews if r.state not in _COMMENT_REVIEW_STATES]
        if decisive:
            latest_decisive = max(decisive, key=lambda r: (r.submitted_at or "", r.id))
            if latest_decisive.commit_id == head_sha:
                continue
            return True
        if any(r.commit_id == head_sha for r in user_reviews):
            continue
        return True
    return False


def _commit_ancestry(
    owner: Any, repo: str, number: int, head_sha: str, api_base: str, token: Any,
) -> tuple[str, ...]:
    """Derive strict parent-chain ancestors of ``head_sha`` from Gitea PR commits.

    Walking cryptographic parent links backward from ``head_sha`` proves ancestry
    regardless of API sort order and never includes commits ahead of ``head_sha``
    or orphaned by a force-push. Best-effort: returns ``()`` on any error.
    """
    if not _OID.fullmatch(head_sha):
        return ()
    try:
        status, body = owner._curl(
            "GET", owner._api(api_base, f"/repos/{repo}/pulls/{number}/commits?limit={_MAX_COMMIT_SHAS}"),
            token,
        )
    except ProviderError:
        return ()
    if status != 200:
        return ()
    try:
        items = json.loads(body)
    except json.JSONDecodeError:
        return ()
    if not isinstance(items, list) or not items:
        return ()
    parents_by_sha: dict[str, list[str]] = {}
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
        parents_by_sha[sha] = [
            parent["sha"] for parent in raw_parents
            if isinstance(parent, dict)
            and isinstance(parent.get("sha"), str)
            and _OID.fullmatch(parent["sha"]) is not None
        ]
    if head_sha not in parents_by_sha:
        return ()
    seen: set[str] = {head_sha}
    ancestors: list[str] = []
    queue: deque[str] = deque([head_sha])
    while queue and len(seen) < _MAX_COMMIT_SHAS:
        current = queue.popleft()
        for parent_sha in parents_by_sha.get(current, ()):
            if parent_sha in parents_by_sha and parent_sha not in seen:
                seen.add(parent_sha)
                ancestors.append(parent_sha)
                queue.append(parent_sha)
                if len(seen) >= _MAX_COMMIT_SHAS:
                    break
    if not ancestors:
        return ()
    return tuple([*reversed(ancestors), head_sha])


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
        raise ProviderError("Gitea provider needs a token to query a PR.")
    status, body = owner._curl(
        "GET", owner._api(api_base, f"/repos/{repo}/pulls/{number}"), token,
    )
    if status != 200:
        raise ProviderError(
            f"Gitea PR #{number} snapshot failed (HTTP {status}).",
            transient=status in (0, 408, 429) or status >= 500,
        )
    try:
        pr = json.loads(body)
    except json.JSONDecodeError as error:
        raise ProviderError("Gitea returned non-JSON PR payload") from error
    if not isinstance(pr, dict):
        raise ProviderError("unexpected Gitea PR payload")
    head, base = pr.get("head") or {}, pr.get("base") or {}
    labels = tuple(
        str(label["name"]) for label in pr.get("labels") or []
        if isinstance(label, dict) and label.get("name")
    )
    mergeable = pr.get("mergeable")
    head_sha = str(head.get("sha", ""))
    reviews = owner._all_review_objs(repo, number, api_base, token)
    commit_shas = (
        _commit_ancestry(owner, repo, number, head_sha, api_base, token)
        if _needs_commit_ancestry(tuple(reviews), head_sha) else ()
    )
    return PRSnapshot(
        pr_state=str(pr.get("state", "")) or "open", endpoint=owner.authority_endpoint(api_base),
        merged=bool(pr.get("merged", False)), head_sha=head_sha,
        base_ref=str(base.get("ref", "")), base_sha=str(base.get("sha") or ""),
        updated_at=str(pr.get("updated_at", "") or ""),
        reviews=tuple(reviews),
        reviews_complete=reviews.complete if isinstance(reviews, ReviewCollection) else None,
        author=str((pr.get("user") or {}).get("login", "")),
        mergeable=mergeable if isinstance(mergeable, bool) else None,
        checks_state=owner._combined_status_state(repo, head_sha, api_base, token),
        labels=labels, title=str(pr.get("title", "")), draft=bool(pr.get("draft", False)),
        commit_shas=commit_shas,
    )
