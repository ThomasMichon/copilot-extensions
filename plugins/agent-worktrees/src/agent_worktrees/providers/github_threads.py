"""Paginated, fail-closed GitHub GraphQL review-thread reports."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from .base import ProviderError, run_cli

if TYPE_CHECKING:
    from .github import GitHubProvider

_MAX_THREAD_PAGES = 50
_MAX_COMMENT_PAGES = 50

_PAGED_THREADS_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!,$after:String){"
    "repository(owner:$owner,name:$name){pullRequest(number:$number){"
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
) -> dict[str, Any]:
    return {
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
) -> tuple[list[dict[str, Any]], bool, str]:
    comments: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    conn: dict[str, Any] = first_conn
    page_info_verified = True
    for _ in range(_MAX_COMMENT_PAGES):
        nodes = conn.get("nodes")
        if not isinstance(nodes, list):
            return comments, False, f"invalid comment nodes for thread {thread_id}"
        has_next, cursor, verified, err = _page_info(conn, allow_absent=allow_absent_page_info)
        if err:
            return comments, False, f"thread {thread_id} comments: {err}"
        if not verified:
            page_info_verified = False
        require_comment_id = verified or not allow_absent_page_info
        for raw in nodes:
            if not isinstance(raw, dict):
                return comments, False, f"invalid comment object in thread {thread_id}"
            try:
                entry = _comment_entry(raw, require_id=require_comment_id)
            except ValueError as exc:
                return comments, False, f"thread {thread_id} comments: {exc}"
            if entry is not None:
                comments.append(entry)
        if not has_next:
            return comments, page_info_verified, ""
        assert cursor is not None
        if cursor in seen_cursors:
            return comments, False, f"thread {thread_id} comments repeated cursor"
        seen_cursors.add(cursor)
        if not thread_id:
            return comments, False, "cannot paginate comments without thread node id"
        payload, gql_err = _graphql_page(
            provider,
            host=host,
            token=token,
            query=_PAGED_COMMENTS_QUERY,
            string_fields={"threadId": thread_id, "after": cursor},
        )
        if gql_err:
            return comments, False, gql_err
        node = (payload.get("data") or {}).get("node")
        next_conn = node.get("comments") if isinstance(node, dict) else None
        if not isinstance(next_conn, dict):
            return comments, False, f"missing comments connection for thread {thread_id}"
        conn = next_conn
    return comments, False, f"thread {thread_id} comments exceeded page bound"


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
        return _report(repo, number, supported=False, complete=False, error=str(exc), threads=[])
    if scoped_capture:
        host = "github.com"
    else:
        try:
            if api_base:
                configured = api_base.strip()
                parsed = urlparse(configured if "://" in configured else "//" + configured)
                if (
                    not parsed.hostname
                    or parsed.username
                    or parsed.password
                    or parsed.scheme not in ("", "http", "https")
                    or any(character.isspace() for character in parsed.netloc)
                ):
                    raise ValueError("invalid configured endpoint")
            host = provider.authority_endpoint(api_base)
            if host in ("api.github.com", "api.github.com:443"):
                host = "github.com"
        except ValueError:
            return _report(
                repo,
                number,
                supported=False,
                complete=False,
                error="GitHub threads endpoint is invalid",
                threads=[],
            )

    threads: list[dict[str, Any]] = []
    seen_cursors: set[str] = set()
    after: str | None = None
    display_index = 0
    completeness_verified = True
    for _ in range(_MAX_THREAD_PAGES):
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
            return _report(repo, number, supported=True, complete=False, error=gql_err, threads=threads)
        repository = (payload.get("data") or {}).get("repository")
        pull_request = repository.get("pullRequest") if isinstance(repository, dict) else None
        conn = pull_request.get("reviewThreads") if isinstance(pull_request, dict) else None
        if not isinstance(conn, dict) or not isinstance(conn.get("nodes"), list):
            return _report(
                repo,
                number,
                supported=True,
                complete=False,
                error=f"GitHub did not return reviewThreads for {repo}#{number}",
                threads=threads,
            )
        has_next, cursor, verified, err = _page_info(conn, allow_absent=scoped_capture)
        if err:
            return _report(repo, number, supported=True, complete=False, error=err, threads=threads)
        if not verified:
            completeness_verified = False
        require_thread_id = verified or not scoped_capture
        for node in conn["nodes"]:
            if not isinstance(node, dict):
                return _report(
                    repo,
                    number,
                    supported=True,
                    complete=False,
                    error="invalid GitHub reviewThread node",
                    threads=threads,
                )
            display_index += 1
            raw_thread_id = node.get("id")
            if isinstance(raw_thread_id, str) and raw_thread_id.strip():
                native_id = raw_thread_id.strip()
            elif require_thread_id:
                return _report(
                    repo,
                    number,
                    supported=True,
                    complete=False,
                    error=f"GitHub reviewThread #{display_index} missing valid native node id",
                    threads=threads,
                )
            else:
                native_id = ""
            comment_conn = node.get("comments")
            if not isinstance(comment_conn, dict):
                return _report(
                    repo,
                    number,
                    supported=True,
                    complete=False,
                    error=f"missing comments connection on thread {native_id or display_index}",
                    threads=threads,
                )
            comments, comments_verified, comment_err = _paginate_thread_comments(
                provider,
                host=host,
                token=token,
                thread_id=native_id,
                first_conn=comment_conn,
                allow_absent_page_info=scoped_capture,
            )
            if comment_err:
                return _report(
                    repo, number, supported=True, complete=False, error=comment_err, threads=threads,
                )
            if not comments_verified:
                completeness_verified = False
            if not comments:
                continue
            if node.get("isResolved"):
                status = "resolved"
            elif node.get("isOutdated"):
                status = "outdated"
            else:
                status = "active"
            line_val = node.get("line")
            orig_line = node.get("originalLine")
            threads.append({
                "id": display_index,
                "native_id": native_id,
                "status": status,
                "file_path": str(node.get("path") or ""),
                "line": line_val if type(line_val) is int else None,
                "original_line": orig_line if type(orig_line) is int else None,
                "resolvable": bool(native_id),
                "comments": comments,
            })
        if not has_next:
            return _report(
                repo,
                number,
                supported=True,
                complete=True if completeness_verified else None,
                error="",
                threads=threads,
            )
        assert cursor is not None
        if cursor in seen_cursors:
            return _report(
                repo,
                number,
                supported=True,
                complete=False,
                error="GitHub reviewThreads repeated pagination cursor",
                threads=threads,
            )
        seen_cursors.add(cursor)
        after = cursor

    return _report(
        repo,
        number,
        supported=True,
        complete=False,
        error="GitHub reviewThreads exceeded page bound",
        threads=threads,
    )
