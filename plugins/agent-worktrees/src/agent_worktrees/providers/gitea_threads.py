"""Paginated, fail-closed Gitea review-comment thread reports."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from .base import ProviderError
from .gitea_pagination import CountedResponse
from .observation_credentials import MAX_SNAPSHOT_REQUESTS

if TYPE_CHECKING:
    from .gitea import GiteaProvider

_PAGE_SIZE = 50


def _report(
    repo: str,
    number: int,
    *,
    supported: bool,
    complete: bool | None,
    error: str,
    threads: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "schema": "agent-worktrees.pr-threads",
        "version": 1,
        "provider": "gitea",
        "repo": repo,
        "pr": number,
        "supported": supported,
        "complete": complete,
        "error": error,
        "threads": threads,
    }


def _comment_entry(raw: dict[str, Any]) -> dict[str, Any] | None:
    body = str(raw.get("body") or "").strip()
    if not body:
        return None
    raw_id = raw.get("id")
    if type(raw_id) is int and raw_id > 0:
        comment_id = str(raw_id)
    elif isinstance(raw_id, str) and raw_id.strip():
        comment_id = raw_id.strip()
    else:
        raise ValueError("missing valid native comment id")
    user = raw.get("user")
    resolver = raw.get("resolver")
    return {
        "id": comment_id,
        "author": str(user.get("login") or "") if isinstance(user, dict) else "",
        "text": body,
        "path": str(raw.get("path") or ""),
        "commit_id": str(raw.get("commit_id") or ""),
        "original_commit_id": str(raw.get("original_commit_id") or ""),
        "created_at": str(raw.get("created_at") or ""),
        "updated_at": str(raw.get("updated_at") or ""),
        "resolved_by": (
            str(resolver.get("login") or "")
            if isinstance(resolver, dict)
            else ""
        ),
    }


def _collect_reviews(
    provider: GiteaProvider,
    repo: str,
    number: int,
    api_base: str,
    token: str,
) -> tuple[list[dict[str, Any]], bool | None, str]:
    reviews: list[dict[str, Any]] = []
    seen: set[int] = set()
    total: int | None = None
    page = 1
    while page <= MAX_SNAPSHOT_REQUESTS:
        try:
            response = provider._curl_with_retry(
                "GET",
                provider._api(
                    api_base,
                    f"/repos/{repo}/pulls/{number}/reviews?limit={_PAGE_SIZE}&page={page}",
                ),
                token,
            )
        except ProviderError as exc:
            return reviews, False, str(exc)
        status, body = response
        if status != 200:
            return reviews, False, f"gitea reviews GET returned HTTP {status} on page {page}"
        count = response.total_count if isinstance(response, CountedResponse) else None
        if page == 1:
            total = count
        elif total is not None and count != total:
            return reviews, False, "gitea review count changed or became unavailable"
        try:
            batch = json.loads(body)
        except json.JSONDecodeError as exc:
            return reviews, False, f"bad reviews JSON on page {page}: {exc}"
        if not isinstance(batch, list) or len(batch) > _PAGE_SIZE:
            return reviews, False, f"invalid reviews page {page}"
        for item in batch:
            if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] < 1:
                return reviews, False, f"invalid review entry on page {page}"
            rid = item["id"]
            if rid in seen:
                return reviews, False, f"overlapping review page {page}"
            seen.add(rid)
            reviews.append(item)
        if total is not None:
            if len(seen) > total:
                return reviews, False, "gitea review count contradicts acquired rows"
            if len(seen) == total or page >= total:
                return reviews, True, ""
        elif not batch:
            return reviews, None, ""
        page += 1
    return reviews, False, "gitea review traversal reached its page bound"


def get_report(
    provider: GiteaProvider,
    repo: str,
    number: int,
    *,
    api_base: str = "",
    token: str | None = None,
) -> dict[str, Any]:
    """Read all Gitea review-comment threads; fail closed on any nested read error."""
    if not token:
        return _report(
            repo,
            number,
            supported=False,
            complete=False,
            error="Gitea provider needs a token to read comment threads.",
            threads=[],
        )
    reviews, reviews_complete, error = _collect_reviews(provider, repo, number, api_base, token)
    if error:
        return _report(repo, number, supported=True, complete=False, error=error, threads=[])

    threads: list[dict[str, Any]] = []
    for review in reviews:
        rid = int(review["id"])
        try:
            status, body = provider._curl_with_retry(
                "GET",
                provider._api(api_base, f"/repos/{repo}/pulls/{number}/reviews/{rid}/comments"),
                token,
            )
        except ProviderError as exc:
            return _report(
                repo,
                number,
                supported=True,
                complete=False,
                error=f"gitea review #{rid} comments read failed: {exc}",
                threads=threads,
            )
        if status != 200:
            return _report(
                repo,
                number,
                supported=True,
                complete=False,
                error=f"gitea review #{rid} comments GET returned HTTP {status}",
                threads=threads,
            )
        try:
            raw_comments = json.loads(body)
        except json.JSONDecodeError as exc:
            return _report(
                repo,
                number,
                supported=True,
                complete=False,
                error=f"gitea review #{rid} comments returned bad JSON: {exc}",
                threads=threads,
            )
        if not isinstance(raw_comments, list):
            return _report(
                repo,
                number,
                supported=True,
                complete=False,
                error=f"gitea review #{rid} comments returned non-list payload",
                threads=threads,
            )
        comments: list[dict[str, Any]] = []
        all_resolved = True
        file_path = ""
        for raw_comment in raw_comments:
            if not isinstance(raw_comment, dict):
                return _report(
                    repo,
                    number,
                    supported=True,
                    complete=False,
                    error=f"gitea review #{rid} comments contained invalid item",
                    threads=threads,
                )
            try:
                entry = _comment_entry(raw_comment)
            except ValueError as exc:
                return _report(
                    repo,
                    number,
                    supported=True,
                    complete=False,
                    error=f"gitea review #{rid} comments invalid: {exc}",
                    threads=threads,
                )
            if entry is None:
                continue
            if not raw_comment.get("resolver"):
                all_resolved = False
            if not file_path and isinstance(raw_comment.get("path"), str) and raw_comment["path"]:
                file_path = raw_comment["path"]
            comments.append(entry)
        if not comments:
            continue
        threads.append({
            "id": rid,
            "native_id": str(rid),
            "status": "resolved" if all_resolved else "active",
            "file_path": file_path,
            "commit_id": str(review.get("commit_id") or ""),
            "submitted_at": str(review.get("submitted_at") or ""),
            "synthetic_grouping": "gitea-review-comments",
            "resolvable": False,
            "comments": comments,
        })
    return _report(
        repo,
        number,
        supported=True,
        complete=reviews_complete,
        error="",
        threads=threads,
    )
