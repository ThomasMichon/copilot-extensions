"""Native iteration-bound discussion reads through the central PR surface."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from .azure_observation import discussion_rows, identity, validate_target
from .azure_observation_reads import AdoReader
from .azure_resolution_evidence import report_candidate, report_evidence


def get_report(
    provider: Any,
    repo: str,
    number: int,
    *,
    api_base: str,
    token: str | None,
    reader_factory: Callable[..., Any] = AdoReader,
) -> dict[str, Any]:
    from .azure_remediation import thread_fingerprint

    reader = reader_factory(provider, repo, number, api_base, token)
    before = reader.pr()
    validate_target(before, provider, repo)
    initial, candidate_error = report_candidate(reader, before, provider, repo, number)
    collection = reader.threads()
    error = collection.error
    threads: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "schema": "agent-worktrees.pr-threads", "version": 1,
        "provider": "azure-devops", "repo": repo, "pr": number,
        "supported": True, "complete": False, "threads": threads, "error": error,
        "resolution_candidate": report_evidence(
            initial, None, complete_report=False, rows=(), error=candidate_error or error,
        ),
    }
    if error:
        return report
    try:
        for discussion, row in discussion_rows(
            collection.records, (before.get("createdBy") or {}).get("id"),
        ):
            comments: list[dict[str, Any]] = []
            for comment in row.get("comments") or []:
                if comment.get("isDeleted") or comment.get("commentType") not in ("text", 1):
                    continue
                text = comment.get("content")
                if not isinstance(text, str):
                    raise ValueError("discussion comment body is unavailable")
                comments.append({
                    "id": str(comment.get("id") or ""),
                    "parent_id": str(comment.get("parentCommentId") or ""),
                    "author_id": identity((comment.get("author") or {}).get("id")),
                    "author": str((comment.get("author") or {}).get("displayName") or ""),
                    "text": text,
                    "published_at": str(comment.get("publishedDate") or ""),
                    "updated_at": str(comment.get("lastUpdatedDate") or ""),
                })
            try:
                fingerprint, reply_error = thread_fingerprint(row), ""
            except ValueError as exc:
                fingerprint, reply_error = "", str(exc)
            threads.append({
                **asdict(discussion), "comments": comments,
                "fingerprint": fingerprint, "reply_error": reply_error,
                "iteration_context": (row.get("pullRequestThreadContext") or {}).get("iterationContext"),
            })
    except ValueError as exc:
        report["error"] = str(exc)
        return report
    after = reader.pr()
    validate_target(after, provider, repo)
    final, final_error = report_candidate(reader, after, provider, repo, number)
    report.update(
        complete=True,
        head_sha=(after.get("lastMergeSourceCommit") or {}).get("commitId") or "",
        observed_head_sha=(before.get("lastMergeSourceCommit") or {}).get("commitId") or "",
        candidate_changed=(after.get("lastMergeSourceCommit") or {}).get("commitId")
        != (before.get("lastMergeSourceCommit") or {}).get("commitId"),
        resolution_candidate=report_evidence(
            initial, final, complete_report=collection.count_verified,
            rows=collection.records, error=candidate_error or final_error,
        ),
    )
    return report
