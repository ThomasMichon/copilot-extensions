"""Paginated, fail-closed GitHub GraphQL review-thread reports."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from .base import ProviderError, run_cli
from .github_thread_resolution import (
    _CONTEXT_QUERY,
    normalize_github_host,
    report_candidate,
    report_evidence,
    thread_fingerprint,
)

if TYPE_CHECKING:
    from .github import GitHubProvider

_MAX_THREAD_PAGES = 50
_MAX_COMMENT_PAGES = 50

_PAGED_THREADS_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!,$after:String){"
    "repository(owner:$owner,name:$name){"
    "id nameWithOwner "
    "pullRequest(number:$number){"
    "id number state headRefName baseRefName headRefOid baseRefOid "
    "headRepository{id nameWithOwner}"
    "headRepositoryOwner{login}"
    "reviewThreads(first:100,after:$after){"
    "pageInfo{hasNextPage endCursor}"
    "nodes{id isResolved isOutdated path line originalLine "
    "comments(first:50){pageInfo{hasNextPage endCursor}"
    "nodes{id databaseId author{login} body createdAt updatedAt "
    "commit{oid} originalCommit{oid}}}}}}}}"
)

_PAGED_COMMENTS_QUERY = (
    "query($threadId:ID!,$after:String!){"
    "node(id:$threadId){... on PullRequestReviewThread{"
    "comments(first:50,after:$after){pageInfo{hasNextPage endCursor}"
    "nodes{id databaseId author{login} body createdAt updatedAt "
    "commit{oid} originalCommit{oid}}}}}}"
)


def _report(
    repo: str,
    number: int,
    *,
    supported: bool,
    complete: bool | None,
    error: str,
    threads: list[dict[str, Any]],
    resolution_candidate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": "agent-worktrees.pr-threads",
        "version": 1,
        "provider": "github",
        "repo": repo,
        "pr": number,
        "supported": supported,
        "complete": complete,
        "error": error,
        "threads": threads,
    }
    if resolution_candidate is not None:
        payload["resolution_candidate"] = resolution_candidate
    return payload


def _graphql_page(
    provider: GitHubProvider,
    *,
    host: str,
    token: str | None,
    query: str,
    string_fields: dict[str, str],
    int_fields: dict[str, int] | None = None,
) -> tuple[dict[str, Any], str]:
    if provider._report_capture is not None:
        from . import github_report_capture

        fields: dict[str, Any] = {**string_fields, **(int_fields or {})}
        capture_threads: Any = github_report_capture.threads
        captured_payload, captured_err = capture_threads(
            provider._report_capture, query, fields,
        )
        return dict(captured_payload) if isinstance(captured_payload, dict) else {}, str(captured_err)
    args = ["gh", "api", "--hostname", host, "graphql", "-f", f"query={query}"]
    for key, value in string_fields.items():
        args += ["-f", f"{key}={value}"]
    for int_key, int_value in (int_fields or {}).items():
        args += ["-F", f"{int_key}={int_value}"]
    env = provider._env(token, host=host)
    if token:
        env.update({
            name: token
            for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
        })
    proc = run_cli(args, env=env)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or f"exit {proc.returncode}"
        return {}, f"gh graphql threads: {detail}"
    try:
        payload = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError as exc:
        return {}, f"bad GraphQL JSON: {exc}"
    if not isinstance(payload, dict):
        return {}, "unexpected GraphQL payload"
    errors = payload.get("errors")
    if isinstance(errors, list) and errors:
        messages = [
            str(item.get("message") or item)
            if isinstance(item, dict)
            else str(item)
            for item in errors[:3]
        ]
        return {}, "gh graphql threads errors: " + "; ".join(messages)
    return payload, ""


def _comment_entry(
    raw: dict[str, Any], *, require_id: bool = True,
) -> dict[str, Any] | None:
    body = str(raw.get("body") or "").strip()
    if not body:
        return None
    raw_id = raw.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        comment_id = raw_id.strip()
    elif require_id:
        raise ValueError("missing valid native comment node id")
    else:
        comment_id = ""
    author = raw.get("author")
    commit = raw.get("commit")
    original_commit = raw.get("originalCommit")
    db_id = raw.get("databaseId")
    return {
        "id": comment_id,
        "database_id": db_id if type(db_id) is int else None,
        "author": str(author.get("login") or "") if isinstance(author, dict) else "",
        "text": body,
        "created_at": str(raw.get("createdAt") or ""),
        "updated_at": str(raw.get("updatedAt") or ""),
        "commit_id": str(commit.get("oid") or "") if isinstance(commit, dict) else "",
        "original_commit_id": (
            str(original_commit.get("oid") or "")
            if isinstance(original_commit, dict)
            else ""
        ),
    }


def _page_info(
    container: dict[str, Any], *, allow_absent: bool = False,
) -> tuple[bool, str | None, bool, str]:
    if "pageInfo" not in container and allow_absent:
        return False, None, False, ""
    info = container.get("pageInfo")
    if not isinstance(info, dict) or type(info.get("hasNextPage")) is not bool:
        return False, None, False, "missing GraphQL pageInfo"
    has_next = bool(info["hasNextPage"])
    cursor = info.get("endCursor")
    if has_next:
        if not isinstance(cursor, str) or not cursor:
            return False, None, False, "GraphQL pageInfo hasNextPage without endCursor"
        return True, cursor, True, ""
    return False, None, True, ""


def _paginate_thread_comments(
    provider: GitHubProvider,
    *,
    host: str,
    token: str | None,
    thread_id: str,
    first_conn: dict[str, Any],
    allow_absent_page_info: bool = False,
) -> tuple[list[dict[str, Any]], bool, bool, str]:
    comments: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    conn: dict[str, Any] = first_conn
    page_info_verified = True
    paged_extra = False
    for _ in range(_MAX_COMMENT_PAGES):
        nodes = conn.get("nodes")
        if not isinstance(nodes, list):
            return comments, False, paged_extra, f"invalid comment nodes for thread {thread_id}"
        has_next, cursor, verified, err = _page_info(conn, allow_absent=allow_absent_page_info)
        if err:
            return comments, False, paged_extra, f"thread {thread_id} comments: {err}"
        if not verified:
            page_info_verified = False
        require_comment_id = verified or not allow_absent_page_info
        for raw in nodes:
            if not isinstance(raw, dict):
                return comments, False, paged_extra, f"invalid comment object in thread {thread_id}"
            try:
                entry = _comment_entry(raw, require_id=require_comment_id)
            except ValueError as exc:
                return comments, False, paged_extra, f"thread {thread_id} comments: {exc}"
            if entry is not None:
                comments.append(entry)
        if not has_next:
            return comments, page_info_verified, paged_extra, ""
        assert cursor is not None
        if cursor in seen_cursors:
            return comments, False, paged_extra, f"thread {thread_id} comments repeated cursor"
        seen_cursors.add(cursor)
        if not thread_id:
            return comments, False, paged_extra, "cannot paginate comments without thread node id"
        paged_extra = True
        payload, gql_err = _graphql_page(
            provider,
            host=host,
            token=token,
            query=_PAGED_COMMENTS_QUERY,
            string_fields={"threadId": thread_id, "after": cursor},
        )
        if gql_err:
            return comments, False, paged_extra, gql_err
        node = (payload.get("data") or {}).get("node")
        next_conn = node.get("comments") if isinstance(node, dict) else None
        if not isinstance(next_conn, dict):
            return comments, False, paged_extra, f"missing comments connection for thread {thread_id}"
        conn = next_conn
    return comments, False, paged_extra, f"thread {thread_id} comments exceeded page bound"


def get_report(
    provider: GitHubProvider,
    repo: str,
    number: int,
    *,
    api_base: str = "",
    token: str | None = None,
) -> dict[str, Any]:
    """Read all GitHub review threads and nested comments with cursor pagination."""
    scoped_capture = provider._report_capture is not None
    try:
        owner, name = provider._split_owner_name(repo)
    except ProviderError as exc:
        return _report(
            repo, number, supported=False, complete=False, error=str(exc), threads=[],
            resolution_candidate=report_evidence(None, None, complete_report=False, error=str(exc)),
        )
    if scoped_capture:
        host = "github.com"
    else:
        try:
            host = normalize_github_host(provider, api_base)
        except ValueError:
            err_msg = "GitHub threads endpoint is invalid"
            return _report(
                repo,
                number,
                supported=False,
                complete=False,
                error=err_msg,
                threads=[],
                resolution_candidate=report_evidence(None, None, complete_report=False, error=err_msg),
            )

    threads: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    after: str | None = None
    display_index = 0
    completeness_verified = True
    initial_candidate: dict[str, Any] | None = None
    final_candidate: dict[str, Any] | None = None
    candidate_error = ""
    candidate_drifted = False
    nested_comments_paged = False
    for page_index in range(_MAX_THREAD_PAGES):
        string_fields = {"owner": owner, "name": name}
        if after is not None:
            string_fields["after"] = after
        payload, gql_err = _graphql_page(
            provider,
            host=host,
            token=token,
            query=_PAGED_THREADS_QUERY,
            string_fields=string_fields,
            int_fields={"number": number},
        )
        if gql_err:
            return _report(
                repo, number, supported=True, complete=False, error=gql_err, threads=threads,
                resolution_candidate=report_evidence(
                    initial_candidate, None, complete_report=False, error=candidate_error or gql_err,
                ),
            )
        repository = (payload.get("data") or {}).get("repository")
        pull_request = repository.get("pullRequest") if isinstance(repository, dict) else None
        conn = pull_request.get("reviewThreads") if isinstance(pull_request, dict) else None
        if not isinstance(conn, dict) or not isinstance(conn.get("nodes"), list):
            err_msg = f"GitHub did not return reviewThreads for {repo}#{number}"
            return _report(
                repo,
                number,
                supported=True,
                complete=False,
                error=err_msg,
                threads=threads,
                resolution_candidate=report_evidence(
                    initial_candidate, None, complete_report=False, error=candidate_error or err_msg,
                ),
            )
        page_candidate, page_cand_err = report_candidate(host, repo, number, repository, pull_request)
        if page_index == 0:
            initial_candidate = page_candidate
            final_candidate = page_candidate
            if page_cand_err:
                candidate_error = page_cand_err
        else:
            if page_candidate is None:
                final_candidate = None
                if page_cand_err and not candidate_error:
                    candidate_error = page_cand_err
            else:
                final_candidate = page_candidate
                if initial_candidate is not None and page_candidate != initial_candidate:
                    candidate_drifted = True
        has_next, cursor, verified, err = _page_info(conn, allow_absent=scoped_capture)
        if err:
            return _report(
                repo, number, supported=True, complete=False, error=err, threads=threads,
                resolution_candidate=report_evidence(
                    initial_candidate, None, complete_report=False, error=candidate_error or err,
                ),
            )
        if not verified:
            completeness_verified = False
        require_thread_id = verified or not scoped_capture
        for node in conn["nodes"]:
            if not isinstance(node, dict):
                err_msg = "invalid GitHub reviewThread node"
                return _report(
                    repo,
                    number,
                    supported=True,
                    complete=False,
                    error=err_msg,
                    threads=threads,
                    resolution_candidate=report_evidence(
                        initial_candidate, None, complete_report=False, error=candidate_error or err_msg,
                    ),
                )
            display_index += 1
            raw_thread_id = node.get("id")
            if isinstance(raw_thread_id, str) and raw_thread_id.strip():
                native_id = raw_thread_id.strip()
            elif require_thread_id:
                err_msg = f"GitHub reviewThread #{display_index} missing valid native node id"
                return _report(
                    repo,
                    number,
                    supported=True,
                    complete=False,
                    error=err_msg,
                    threads=threads,
                    resolution_candidate=report_evidence(
                        initial_candidate, None, complete_report=False, error=candidate_error or err_msg,
                    ),
                )
            else:
                native_id = ""
            comment_conn = node.get("comments")
            if not isinstance(comment_conn, dict):
                err_msg = f"missing comments connection on thread {native_id or display_index}"
                return _report(
                    repo,
                    number,
                    supported=True,
                    complete=False,
                    error=err_msg,
                    threads=threads,
                    resolution_candidate=report_evidence(
                        initial_candidate, None, complete_report=False, error=candidate_error or err_msg,
                    ),
                )
            comments, comments_verified, paged_extra, comment_err = _paginate_thread_comments(
                provider,
                host=host,
                token=token,
                thread_id=native_id,
                first_conn=comment_conn,
                allow_absent_page_info=scoped_capture,
            )
            if paged_extra:
                nested_comments_paged = True
            if comment_err:
                return _report(
                    repo, number, supported=True, complete=False, error=comment_err, threads=threads,
                    resolution_candidate=report_evidence(
                        initial_candidate, None, complete_report=False,
                        error=candidate_error or comment_err,
                    ),
                )
            if not comments_verified:
                completeness_verified = False
            if not comments:
                continue
            raw_resolved = node.get("isResolved")
            raw_outdated = node.get("isOutdated")
            if raw_resolved:
                status = "resolved"
            elif raw_outdated:
                status = "outdated"
            else:
                status = "active"
            line_val = node.get("line")
            orig_line = node.get("originalLine")
            file_path = str(node.get("path") or "")
            thread_entry: dict[str, Any] = {
                "id": display_index,
                "native_id": native_id,
                "status": status,
                "is_resolved": bool(raw_resolved),
                "is_outdated": bool(raw_outdated),
                "file_path": file_path,
                "line": line_val if type(line_val) is int else None,
                "original_line": orig_line if type(orig_line) is int else None,
                "resolvable": bool(native_id),
                "comments": comments,
            }
            if type(raw_resolved) is bool and type(raw_outdated) is bool:
                try:
                    thread_entry["fingerprint"] = thread_fingerprint(thread_entry)
                except ValueError:
                    thread_entry["fingerprint"] = ""
            else:
                thread_entry["fingerprint"] = ""
            threads.append(thread_entry)
        if not has_next:
            if nested_comments_paged and initial_candidate is not None and not scoped_capture:
                ctx_payload, ctx_err = _graphql_page(
                    provider,
                    host=host,
                    token=token,
                    query=_CONTEXT_QUERY,
                    string_fields={"owner": owner, "name": name},
                    int_fields={"number": number},
                )
                if ctx_err:
                    final_candidate = None
                    candidate_error = ctx_err
                else:
                    ctx_repo = (ctx_payload.get("data") or {}).get("repository")
                    ctx_pr = ctx_repo.get("pullRequest") if isinstance(ctx_repo, dict) else None
                    final_candidate, final_err = report_candidate(host, repo, number, ctx_repo, ctx_pr)
                    if final_err:
                        candidate_error = final_err
                    elif final_candidate != initial_candidate:
                        candidate_drifted = True
            if candidate_drifted:
                resolution_candidate = report_evidence(
                    initial_candidate,
                    final_candidate,
                    complete_report=False,
                    error="Native candidate changed during discussion acquisition",
                )
                resolution_candidate["changed"] = True
            else:
                resolution_candidate = report_evidence(
                    initial_candidate,
                    final_candidate,
                    complete_report=completeness_verified,
                    error=candidate_error,
                )
            return _report(
                repo,
                number,
                supported=True,
                complete=True if completeness_verified else None,
                error="",
                threads=threads,
                resolution_candidate=resolution_candidate,
            )
        assert cursor is not None
        if cursor in seen_cursors:
            err_msg = "GitHub reviewThreads repeated pagination cursor"
            return _report(
                repo,
                number,
                supported=True,
                complete=False,
                error=err_msg,
                threads=threads,
                resolution_candidate=report_evidence(
                    initial_candidate, None, complete_report=False, error=candidate_error or err_msg,
                ),
            )
        seen_cursors.add(cursor)
        after = cursor

    err_msg = "GitHub reviewThreads exceeded page bound"
    return _report(
        repo,
        number,
        supported=True,
        complete=False,
        error=err_msg,
        threads=threads,
        resolution_candidate=report_evidence(
            initial_candidate, None, complete_report=False, error=candidate_error or err_msg,
        ),
    )
