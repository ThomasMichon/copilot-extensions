"""Enriched PR thread extraction and reviewer-roster normalization across providers."""

from __future__ import annotations

from typing import Any

from .github_contract import (
    PR_ISSUE_COMMENTS_QUERY,
    PR_LATEST_REVIEWS_QUERY,
    PR_REVIEW_REQUESTS_QUERY,
    PR_REVIEWS_QUERY,
    THREADS_QUERY,
    parse_repo_slug,
)
from .protocol_base import ResolvedToken
from .repo_config import ResolvedRepoConfig

_ADO_COMMENT_TYPE_MAP = {
    "0": "unknown",
    "1": "text",
    "2": "code_change",
    "3": "system",
    "unknown": "unknown",
    "text": "text",
    "codechange": "code_change",
    "code_change": "code_change",
    "system": "system",
}


def _normalize_ado_comment_type(raw: Any) -> str:
    if raw is None:
        return "text"
    key = str(raw).strip().lower()
    return _ADO_COMMENT_TYPE_MAP.get(key, key or "text")


def _normalize_ado_pos(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    line = raw.get("line")
    if type(line) is not int or line < 1:
        return None
    out: dict[str, int] = {"line": line}
    offset = raw.get("offset")
    if type(offset) is int and offset >= 0:
        out["offset"] = offset
    return out


def _unwrap_ado_properties(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not key:
            continue
        if isinstance(val, dict) and "$value" in val:
            unwrapped = val["$value"]
        else:
            unwrapped = val
        if isinstance(unwrapped, (str, int, float, bool)) or unwrapped is None:
            out[key] = unwrapped
    return out


def _extract_ado_iteration_id(item: dict[str, Any]) -> int | None:
    pr_ctx = item.get("pullRequestThreadContext")
    if not isinstance(pr_ctx, dict):
        return None
    iter_ctx = pr_ctx.get("iterationContext")
    if not isinstance(iter_ctx, dict):
        return None
    for field in ("secondComparingIteration", "firstComparingIteration"):
        val = iter_ctx.get(field)
        if type(val) is int and val > 0:
            return val
    return None


def extract_ado_threads(items: list[Any]) -> list[dict[str, Any]]:
    """Normalize Azure DevOps PR threads with comment types, author IDs, line ranges, and properties."""
    threads: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or item.get("isDeleted"):
            continue
        comments: list[dict[str, Any]] = []
        for c in item.get("comments") or []:
            if not isinstance(c, dict) or c.get("isDeleted"):
                continue
            ctype = _normalize_ado_comment_type(c.get("commentType"))
            if ctype == "system":
                continue
            text = str(c.get("content") or "").strip()
            if not text:
                continue
            author = c.get("author") or {}
            author_dict = author if isinstance(author, dict) else {}
            parent_id = c.get("parentCommentId")
            comments.append({
                "id": str(c.get("id") or ""),
                "parent_comment_id": parent_id if type(parent_id) is int else 0,
                "comment_type": ctype,
                "author": str(author_dict.get("displayName") or author_dict.get("uniqueName") or ""),
                "author_id": str(author_dict.get("id") or ""),
                "author_email": str(author_dict.get("uniqueName") or ""),
                "body": text,
                "created_at": str(c.get("publishedDate") or ""),
                "updated_at": str(c.get("lastUpdatedDate") or ""),
            })
        if not comments:
            continue
        ctx = item.get("threadContext")
        ctx_dict = ctx if isinstance(ctx, dict) else {}
        thread_status = str(item.get("status") or "").lower()
        right_start = _normalize_ado_pos(ctx_dict.get("rightFileStart"))
        right_end = _normalize_ado_pos(ctx_dict.get("rightFileEnd"))
        left_start = _normalize_ado_pos(ctx_dict.get("leftFileStart"))
        left_end = _normalize_ado_pos(ctx_dict.get("leftFileEnd"))
        path = str(ctx_dict.get("filePath") or "")
        line_num = (
            right_start["line"]
            if right_start is not None
            else (left_start["line"] if left_start is not None else None)
        )
        side = "RIGHT" if right_start is not None else ("LEFT" if left_start is not None else "")
        threads.append({
            "id": str(item.get("id") or ""),
            "kind": "review_thread" if path else "pr_thread",
            "scope": "inline" if path else "pr",
            "status": thread_status,
            "is_resolved": thread_status in {"fixed", "closed", "wontfix", "bydesign"},
            "is_outdated": False,
            "path": path,
            "line": line_num,
            "side": side,
            "right_file_start": right_start,
            "right_file_end": right_end,
            "left_file_start": left_start,
            "left_file_end": left_end,
            "iteration_id": _extract_ado_iteration_id(item),
            "properties": _unwrap_ado_properties(item.get("properties")),
            "comments": comments,
        })
    return threads


def _decode_gh_issue_comments(nodes: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in nodes:
        if not isinstance(c, dict):
            continue
        author = c.get("author") or {}
        out.append({
            "id": str(c.get("id") or ""),
            "kind": "issue_comment",
            "scope": "pr",
            "author": str(author.get("login") or "") if isinstance(author, dict) else "",
            "body": str(c.get("body") or ""),
            "created_at": str(c.get("createdAt") or ""),
            "updated_at": str(c.get("updatedAt") or ""),
        })
    return out


def _decode_gh_reviews(nodes: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for r in nodes:
        if not isinstance(r, dict):
            continue
        author = r.get("author") or {}
        commit = r.get("commit") or {}
        out.append({
            "id": str(r.get("id") or ""),
            "kind": "review_summary",
            "scope": "pr",
            "author": str(author.get("login") or "") if isinstance(author, dict) else "",
            "state": str(r.get("state") or "").upper(),
            "body": str(r.get("body") or ""),
            "commit_sha": str(commit.get("oid") or "") if isinstance(commit, dict) else "",
            "submitted_at": str(r.get("submittedAt") or ""),
        })
    return out


def _paginate_gh_pr_connection(
    driver: Any,
    query: str,
    field: str,
    decoder: Any,
    owner: str,
    name: str,
    number: int,
    initial_cursor: str,
    *,
    config: ResolvedRepoConfig,
    token: ResolvedToken,
) -> tuple[list[dict[str, Any]], bool]:
    collected: list[dict[str, Any]] = []
    cursor: str | None = initial_cursor
    for _ in range(20):
        payload = driver._graphql(
            query,
            {"owner": owner, "name": name, "number": number, "cursor": cursor},
            config=config,
            token=token,
        )
        pr = driver._require_pr_node(payload, f"{owner}/{name}", number)
        conn = pr.get(field) or {}
        collected.extend(decoder(conn.get("nodes") or []))
        page_info = conn.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            return collected, False
        if not page_info.get("endCursor"):
            return collected, True
        cursor = str(page_info["endCursor"])
    return collected, True


def fetch_github_threads(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    token: ResolvedToken | None = None,
) -> dict[str, Any]:
    """Fetch GitHub inline review threads (open & resolved), top-level issue comments, and review summaries."""
    owner, name = parse_repo_slug(repo)
    tok = driver._token(config, token)
    threads: list[dict[str, Any]] = []
    issue_comments: list[dict[str, Any]] = []
    reviews: list[dict[str, Any]] = []
    issue_comments_truncated = False
    reviews_truncated = False
    threads_truncated = False
    cursor: str | None = None

    for page in range(20):
        payload = driver._graphql(
            THREADS_QUERY,
            {
                "owner": owner,
                "name": name,
                "number": number,
                "cursor": cursor,
                "includeDiscussion": page == 0,
            },
            config=config,
            token=tok,
        )
        pr = driver._require_pr_node(payload, repo, number)
        if page == 0:
            ic_conn = pr.get("comments") or {}
            if isinstance(ic_conn, dict):
                issue_comments.extend(_decode_gh_issue_comments(ic_conn.get("nodes") or []))
                ic_pi = ic_conn.get("pageInfo") or {}
                if ic_pi.get("hasNextPage"):
                    if ic_pi.get("endCursor"):
                        extra_ic, issue_comments_truncated = _paginate_gh_pr_connection(
                            driver, PR_ISSUE_COMMENTS_QUERY, "comments", _decode_gh_issue_comments,
                            owner, name, number, str(ic_pi["endCursor"]), config=config, token=tok,
                        )
                        issue_comments.extend(extra_ic)
                    else:
                        issue_comments_truncated = True
            rv_conn = pr.get("reviews") or {}
            if isinstance(rv_conn, dict):
                reviews.extend(_decode_gh_reviews(rv_conn.get("nodes") or []))
                rv_pi = rv_conn.get("pageInfo") or {}
                if rv_pi.get("hasNextPage"):
                    if rv_pi.get("endCursor"):
                        extra_rv, reviews_truncated = _paginate_gh_pr_connection(
                            driver, PR_REVIEWS_QUERY, "reviews", _decode_gh_reviews,
                            owner, name, number, str(rv_pi["endCursor"]), config=config, token=tok,
                        )
                        reviews.extend(extra_rv)
                    else:
                        reviews_truncated = True

        rt = pr.get("reviewThreads") or {}
        for node in rt.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            thread_id = str(node.get("id") or "")
            comments_conn = node.get("comments") or {}
            comments = driver._decode_thread_comments(comments_conn.get("nodes") or [])
            c_page_info = comments_conn.get("pageInfo") or {}
            comments_truncated = False
            if thread_id and c_page_info.get("hasNextPage") and c_page_info.get("endCursor"):
                extra, comments_truncated = driver._paginate_thread_comments(
                    thread_id, str(c_page_info["endCursor"]), config=config, token=tok,
                )
                comments.extend(extra)
            start_line = (
                node.get("startLine")
                if node.get("startLine") is not None
                else node.get("originalStartLine")
            )
            threads.append({
                "id": thread_id,
                "kind": "review_thread",
                "scope": "inline",
                "is_resolved": bool(node.get("isResolved", False)),
                "is_outdated": bool(node.get("isOutdated", False)),
                "path": str(node.get("path") or ""),
                "line": node.get("line") if node.get("line") is not None else node.get("originalLine"),
                "start_line": start_line,
                "side": str(node.get("diffSide") or ""),
                "comments": comments,
                "comments_truncated": comments_truncated,
            })
        page_info = rt.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        if not page_info.get("endCursor") or page == 19:
            threads_truncated = True
            break
        cursor = str(page_info["endCursor"])

    return {
        "repo": repo,
        "number": number,
        "provider": "github",
        "supported": True,
        "threads": threads,
        "issue_comments": issue_comments,
        "reviews": reviews,
        "threads_truncated": threads_truncated,
        "issue_comments_truncated": issue_comments_truncated,
        "reviews_truncated": reviews_truncated,
    }


def normalize_ado_reviewers(reviewers: list[Any]) -> list[dict[str, Any]]:
    """Normalize Azure DevOps PR reviewer roster entries."""
    out: list[dict[str, Any]] = []
    for item in reviewers:
        if not isinstance(item, dict):
            continue
        raw_vote = item.get("vote")
        vote = int(raw_vote) if isinstance(raw_vote, int) and not isinstance(raw_vote, bool) else 0
        out.append({
            "id": str(item.get("id") or ""),
            "display_name": str(item.get("displayName") or ""),
            "unique_name": str(item.get("uniqueName") or ""),
            "vote": vote,
            "is_required": bool(item.get("isRequired", False)),
            "is_container": bool(item.get("isContainer", False)),
            "has_declined": bool(item.get("hasDeclined", False)),
        })
    return out


def normalize_github_reviewers(pr: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize GitHub PR requested reviewers and latest submitted reviews into a unified roster."""
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    rev_conn = pr.get("latestReviews") or pr.get("reviews") or {}
    if isinstance(rev_conn, dict):
        for r in rev_conn.get("nodes") or []:
            if not isinstance(r, dict):
                continue
            author = r.get("author") or {}
            login = str(author.get("login") or "").strip() if isinstance(author, dict) else ""
            if not login:
                continue
            commit = r.get("commit") or {}
            by_key[("user", login.casefold())] = {
                "login": login,
                "state": str(r.get("state") or "").upper(),
                "commit_sha": str(commit.get("oid") or "") if isinstance(commit, dict) else "",
                "submitted_at": str(r.get("submittedAt") or ""),
                "is_requested": False,
                "kind": "user",
            }
    req_conn = pr.get("reviewRequests") or {}
    if isinstance(req_conn, dict):
        for node in req_conn.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            rr = node.get("requestedReviewer") or {}
            if not isinstance(rr, dict):
                continue
            login = str(rr.get("login") or rr.get("slug") or rr.get("name") or "").strip()
            if not login:
                continue
            kind = "team" if ("slug" in rr and "login" not in rr) else "user"
            key = (kind, login.casefold())
            existing = by_key.get(key)
            if existing is not None:
                existing["is_requested"] = True
            else:
                by_key[key] = {
                    "login": login,
                    "state": "REQUESTED",
                    "commit_sha": "",
                    "submitted_at": "",
                    "is_requested": True,
                    "kind": kind,
                }
    return list(by_key.values())


def fetch_github_reviewers(
    driver: Any,
    owner: str,
    name: str,
    number: int,
    pr: dict[str, Any],
    *,
    config: ResolvedRepoConfig,
    token: ResolvedToken,
) -> tuple[list[dict[str, Any]], bool]:
    """Paginate GitHub ``latestReviews`` and ``reviewRequests`` connections and return ``(reviewers, truncated)``."""
    truncated = False
    rev_conn = pr.get("latestReviews")
    rev_nodes: list[Any] = list(rev_conn.get("nodes") or []) if isinstance(rev_conn, dict) else []
    if isinstance(rev_conn, dict):
        rev_pi = rev_conn.get("pageInfo") or {}
        if rev_pi.get("hasNextPage"):
            if rev_pi.get("endCursor"):
                extra_revs, rev_trunc = _paginate_gh_pr_connection(
                    driver, PR_LATEST_REVIEWS_QUERY, "latestReviews", lambda ns: list(ns),
                    owner, name, number, str(rev_pi["endCursor"]), config=config, token=token,
                )
                rev_nodes.extend(extra_revs)
                truncated = truncated or rev_trunc
            else:
                truncated = True

    req_conn = pr.get("reviewRequests")
    req_nodes: list[Any] = list(req_conn.get("nodes") or []) if isinstance(req_conn, dict) else []
    if isinstance(req_conn, dict):
        req_pi = req_conn.get("pageInfo") or {}
        if req_pi.get("hasNextPage"):
            if req_pi.get("endCursor"):
                extra_reqs, req_trunc = _paginate_gh_pr_connection(
                    driver, PR_REVIEW_REQUESTS_QUERY, "reviewRequests", lambda ns: list(ns),
                    owner, name, number, str(req_pi["endCursor"]), config=config, token=token,
                )
                req_nodes.extend(extra_reqs)
                truncated = truncated or req_trunc
            else:
                truncated = True

    merged_pr = {
        "latestReviews": {"nodes": rev_nodes} if isinstance(rev_conn, dict) else pr.get("reviews"),
        "reviewRequests": {"nodes": req_nodes},
    }
    return normalize_github_reviewers(merged_pr), truncated


def normalize_gitea_reviewers(reviews: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize Gitea PR reviewers from latest non-dismissed review per login."""
    latest: dict[str, tuple[int, dict[str, Any]]] = {}
    for r in reviews:
        if not isinstance(r, dict) or r.get("dismissed"):
            continue
        user = r.get("user") or {}
        login = str(user.get("login") or "").strip() if isinstance(user, dict) else ""
        if not login:
            continue
        rid = int(r.get("id") or 0)
        key = login.casefold()
        prev = latest.get(key)
        if prev is None or rid >= prev[0]:
            latest[key] = (rid, {
                "login": login,
                "state": str(r.get("state") or "").upper(),
                "commit_sha": str(r.get("commit_id") or ""),
                "submitted_at": str(r.get("submitted_at") or ""),
                "is_requested": str(r.get("state") or "").upper() == "REQUEST_REVIEW",
                "kind": "user",
            })
    return [row for _, row in latest.values()]


__all__ = [
    "extract_ado_threads",
    "fetch_github_reviewers",
    "fetch_github_threads",
    "normalize_ado_reviewers",
    "normalize_github_reviewers",
    "normalize_gitea_reviewers",
]
