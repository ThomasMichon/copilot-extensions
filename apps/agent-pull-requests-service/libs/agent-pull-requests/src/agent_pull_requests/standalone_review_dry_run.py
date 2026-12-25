"""Prerequisite-verified ``--dry-run`` evaluation helpers for standalone reviewer writes.

Covers ``comment``, ``review``, ``resolve-thread``, and ``reopen-thread`` with
read-only credential, target, head-SHA, shadow_only, mention, inline-anchor,
vote, and thread-ownership validation — performing ZERO mutating HTTP requests.
"""

from __future__ import annotations

import argparse
import json
from typing import Any

from .cli_convergence import build_mutation_dry_run
from .protocol_base import (
    ProtocolError,
    ResolvedToken,
    effective_shadow_only,
    enforce_mutation_allowed,
    reject_disallowed_mention,
)
from .protocol_review_writes import (
    build_ado_thread_context,
    build_github_review_comment,
    build_gitea_review_comment,
    lookup_ado_vote_code,
    normalize_ado_thread_status,
    normalize_provider_review_event,
    validate_provider_thread_id,
)
from .repo_config import ResolvedRepoConfig
from .standalone_dry_run import _resolve_driver_token_once, emit_dry_run_error


_GITHUB_WIRE_REVIEW_EVENT = {
    "APPROVED": "APPROVE",
    "CHANGES_REQUESTED": "REQUEST_CHANGES",
    "COMMENTED": "COMMENT",
}

_GITEA_WIRE_REVIEW_EVENT = {
    "APPROVED": "APPROVED",
    "CHANGES_REQUESTED": "REQUEST_CHANGES",
    "COMMENTED": "COMMENT",
}


def _extract_head_sha(pr_status: dict[str, Any]) -> str:
    for key in ("headRefOid", "head_sha", "source_sha"):
        val = pr_status.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _read_live_status(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    token: ResolvedToken | None,
) -> dict[str, Any]:
    raw = (
        driver.get_status(repo, number, config=config, token=token)
        if token is not None
        else driver.get_status(repo, number, config=config)
    )
    return raw if isinstance(raw, dict) else {}


def _check_expected_head(
    pr_status: dict[str, Any],
    expected_head: str | None,
    *,
    repo: str,
    number: int,
) -> tuple[str, bool | None]:
    observed = _extract_head_sha(pr_status)
    if not expected_head:
        return observed, None
    if not observed or observed.lower() != expected_head.strip().lower():
        raise ValueError(
            f"head SHA mismatch on {repo}#{number}: expected {expected_head}, "
            f"observed {observed or '<missing>'}"
        )
    return observed, True


def _verify_thread_read_only(
    driver: Any,
    repo: str,
    number: int,
    thread_id: str,
    *,
    config: ResolvedRepoConfig,
    token: ResolvedToken | None,
) -> tuple[bool | None, str]:
    """Perform a read-only thread existence/ownership check when supported by ``driver``."""
    if config.protocol == "github":
        verifier = getattr(driver, "verify_thread_owner", None)
        if callable(verifier):
            verifier(repo, number, thread_id, config=config, token=token)
            return True, ""
        return None, ""
    if config.protocol == "azure-devops":
        reader = getattr(driver, "get_thread", None)
        if callable(reader):
            thread_obj = (
                reader(repo, number, thread_id, config=config, token=token)
                if token is not None
                else reader(repo, number, thread_id, config=config)
            )
            current_status = str(thread_obj.get("status") or "") if isinstance(thread_obj, dict) else ""
            return True, current_status
        return None, ""
    return None, ""


def execute_comment_dry_run(
    args: argparse.Namespace,
    *,
    driver: Any,
    repo: str,
    number: int,
    body: str,
    mode: str,
    anchor: dict[str, Any] | None,
    thread_id: str | None,
    config: ResolvedRepoConfig,
) -> int:
    """Validate ``comment --dry-run`` prerequisites and emit a DryRunPlan without mutating."""
    enforce_mutation_allowed(
        "post_comment",
        provider=config.protocol,
        shadow_only=effective_shadow_only(
            bool(getattr(driver, "shadow_only", False)), config.shadow_only,
        ),
    )
    reject_disallowed_mention(body, what="comment")

    validated_tid: str | None = None
    planned_payload: dict[str, Any]
    if mode == "reply":
        assert thread_id is not None
        validated_tid = validate_provider_thread_id(thread_id, protocol=config.protocol)
        if config.protocol == "azure-devops":
            planned_payload = {
                "endpoint": f"POST /pullRequests/{number}/threads/{validated_tid}/comments",
                "body": {"content": body, "parentCommentId": 1, "commentType": 1},
            }
        else:
            planned_payload = {
                "operation": "addPullRequestReviewThreadReply",
                "thread_id": validated_tid,
                "body": body,
            }
    elif mode == "inline":
        assert anchor is not None
        if config.protocol == "azure-devops":
            planned_payload = {
                "endpoint": f"POST /pullRequests/{number}/threads",
                "body": {
                    "comments": [{"parentCommentId": 0, "content": body, "commentType": 1}],
                    "status": "active",
                    "threadContext": build_ado_thread_context(anchor),
                },
            }
        elif config.protocol == "github":
            planned_payload = {
                "endpoint": f"POST /repos/{repo}/pulls/{number}/reviews",
                "body": {
                    "event": "COMMENT",
                    "comments": [build_github_review_comment(anchor, body)],
                },
            }
        else:
            planned_payload = {
                "endpoint": f"POST /repos/{repo}/pulls/{number}/reviews",
                "body": {
                    "event": "COMMENT",
                    "body": "",
                    "comments": [build_gitea_review_comment(anchor, body)],
                },
            }
    else:
        if config.protocol == "azure-devops":
            planned_payload = {
                "endpoint": f"POST /pullRequests/{number}/threads",
                "body": {
                    "comments": [{"parentCommentId": 0, "content": body, "commentType": 1}],
                    "status": "active",
                },
            }
        else:
            planned_payload = {
                "endpoint": f"POST /repos/{repo}/issues/{number}/comments",
                "body": {"body": body},
            }

    resolved_tok = _resolve_driver_token_once(driver, config)
    pr_status = _read_live_status(driver, repo, number, config=config, token=resolved_tok)
    head_sha, expected_head_ok = _check_expected_head(
        pr_status, getattr(args, "expected_head", None), repo=repo, number=number,
    )
    thread_verified: bool | None = None
    thread_status = ""
    if mode == "reply" and validated_tid is not None:
        thread_verified, thread_status = _verify_thread_read_only(
            driver, repo, number, validated_tid, config=config, token=resolved_tok,
        )

    prerequisites: dict[str, Any] = {
        "protocol": config.protocol,
        "api_base": config.api_base,
        "config_source": config.source,
        "project": config.project,
        "credentials_verified": True,
        "target_reachable": True,
        "state": str(pr_status.get("state") or ""),
        "head_sha": head_sha,
        "mentions_sanitized": not bool(getattr(args, "allow_mentions", False)),
        "disallowed_mentions_ok": True,
    }
    if resolved_tok is not None and resolved_tok.auth_kind:
        prerequisites["auth_kind"] = resolved_tok.auth_kind
    if expected_head_ok is not None:
        prerequisites["expected_head_ok"] = expected_head_ok
    if thread_verified is not None:
        prerequisites["thread_verified"] = thread_verified
        if thread_status:
            prerequisites["thread_status"] = thread_status

    args.repo = repo
    args.number = number
    extra: dict[str, object] = {
        "protocol": config.protocol,
        "api_base": config.api_base,
        "mode": mode,
        "planned_payload": planned_payload,
        "prerequisites": prerequisites,
    }
    if validated_tid is not None:
        extra["thread_id"] = validated_tid
    if anchor is not None:
        extra["anchor"] = anchor
    plan = build_mutation_dry_run(args, extra_step_fields=extra)
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0


def execute_review_dry_run(
    args: argparse.Namespace,
    *,
    driver: Any,
    repo: str,
    number: int,
    raw_event: str,
    body: str,
    comments: tuple[dict[str, Any], ...],
    config: ResolvedRepoConfig,
) -> int:
    """Validate ``review --dry-run`` prerequisites and emit a DryRunPlan without mutating."""
    raw_vote = lookup_ado_vote_code(raw_event) if config.protocol == "azure-devops" else None
    enforce_mutation_allowed(
        "submit_review",
        provider=config.protocol,
        shadow_only=effective_shadow_only(
            bool(getattr(driver, "shadow_only", False)), config.shadow_only,
        ),
        vote=raw_vote,
    )
    canonical_event, ado_vote = normalize_provider_review_event(
        raw_event, protocol=config.protocol,
    )
    if body:
        reject_disallowed_mention(body, what="review")
    for item in comments:
        reject_disallowed_mention(str(item.get("body") or ""), what="review comment")
    if canonical_event == "COMMENTED" and not body.strip() and not comments:
        raise ValueError("COMMENTED review requires a non-empty --body/--body-file or --comments-file")
    if config.protocol == "github" and canonical_event == "CHANGES_REQUESTED" and not body.strip():
        raise ValueError(
            "GitHub CHANGES_REQUESTED review requires a non-empty summary --body or --body-file "
            "(inline comments alone do not satisfy GitHub's REQUEST_CHANGES contract)"
        )

    if config.protocol == "azure-devops":
        inline_planned = [
            {
                "comments": [{"parentCommentId": 0, "content": str(c["body"]), "commentType": 1}],
                "status": "active",
                "threadContext": build_ado_thread_context(c),
            }
            for c in comments
        ]
        planned_payload: dict[str, Any] = {
            "event": canonical_event,
            "vote": ado_vote,
            "summary_comment": body if body.strip() else None,
            "inline_threads": inline_planned,
        }
    elif config.protocol == "github":
        gh_comments = [build_github_review_comment(c, str(c["body"])) for c in comments]
        planned_payload = {
            "endpoint": f"POST /repos/{repo}/pulls/{number}/reviews",
            "event": _GITHUB_WIRE_REVIEW_EVENT[canonical_event],
            "body": body,
            "comments": gh_comments,
        }
    else:
        gitea_comments = [build_gitea_review_comment(c, str(c["body"])) for c in comments]
        planned_payload = {
            "endpoint": f"POST /repos/{repo}/pulls/{number}/reviews",
            "event": _GITEA_WIRE_REVIEW_EVENT[canonical_event],
            "body": body,
            "comments": gitea_comments,
        }

    resolved_tok = _resolve_driver_token_once(driver, config)
    pr_status = _read_live_status(driver, repo, number, config=config, token=resolved_tok)
    head_sha, expected_head_ok = _check_expected_head(
        pr_status, getattr(args, "expected_head", None), repo=repo, number=number,
    )

    reviewer_identity_ok: bool | None = None
    if config.protocol == "azure-devops" and ado_vote is not None:
        id_reader = getattr(driver, "_authenticated_user_id", None)
        if callable(id_reader) and resolved_tok is not None:
            uid = id_reader(config, resolved_tok)
            if not isinstance(uid, str) or not uid.strip():
                emit_dry_run_error(
                    "Azure DevOps connectionData did not include authenticatedUser.id",
                    repo=repo,
                    number=number,
                )
                return 2
            reviewer_identity_ok = True

    prerequisites: dict[str, Any] = {
        "protocol": config.protocol,
        "api_base": config.api_base,
        "config_source": config.source,
        "project": config.project,
        "credentials_verified": True,
        "target_reachable": True,
        "state": str(pr_status.get("state") or ""),
        "head_sha": head_sha,
        "mentions_sanitized": not bool(getattr(args, "allow_mentions", False)),
        "disallowed_mentions_ok": True,
        "inline_comment_count": len(comments),
    }
    if resolved_tok is not None and resolved_tok.auth_kind:
        prerequisites["auth_kind"] = resolved_tok.auth_kind
    if expected_head_ok is not None:
        prerequisites["expected_head_ok"] = expected_head_ok
    if reviewer_identity_ok is not None:
        prerequisites["reviewer_identity_verified"] = reviewer_identity_ok

    args.repo = repo
    args.number = number
    extra: dict[str, object] = {
        "protocol": config.protocol,
        "api_base": config.api_base,
        "event": canonical_event,
        "inline_comment_count": len(comments),
        "planned_payload": planned_payload,
        "prerequisites": prerequisites,
    }
    if config.protocol == "azure-devops":
        extra["vote"] = ado_vote
    plan = build_mutation_dry_run(args, extra_step_fields=extra)
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0


def execute_thread_resolution_dry_run(
    args: argparse.Namespace,
    *,
    driver: Any,
    repo: str,
    number: int,
    thread_id: str,
    resolved: bool,
    resolution_status: str | None,
    config: ResolvedRepoConfig,
) -> int:
    """Validate ``resolve-thread`` / ``reopen-thread`` ``--dry-run`` without mutating."""
    enforce_mutation_allowed(
        "set_thread_resolved",
        provider=config.protocol,
        shadow_only=effective_shadow_only(
            bool(getattr(driver, "shadow_only", False)), config.shadow_only,
        ),
    )
    if config.protocol == "gitea":
        raise ProtocolError(
            "Gitea REST v1 does not support per-thread resolution via API"
        )
    validated_tid = validate_provider_thread_id(thread_id, protocol=config.protocol)
    target_status: str
    if config.protocol == "azure-devops":
        try:
            target_status = normalize_ado_thread_status(resolution_status, resolved=resolved)
        except ProtocolError as exc:
            raise ValueError(str(exc)) from None
        planned_payload: dict[str, Any] = {
            "endpoint": f"PATCH /pullRequests/{number}/threads/{validated_tid}",
            "body": {"status": target_status},
        }
    else:
        if resolution_status is not None and resolution_status.strip().lower() not in {"", "fixed"}:
            raise ValueError(
                f"--status {resolution_status!r} is only supported on Azure DevOps repositories; "
                "GitHub thread resolution only supports resolved/unresolved"
            )
        target_status = "resolved" if resolved else "active"
        planned_payload = {
            "operation": "resolveReviewThread" if resolved else "unresolveReviewThread",
            "thread_id": validated_tid,
        }

    resolved_tok = _resolve_driver_token_once(driver, config)
    pr_status = _read_live_status(driver, repo, number, config=config, token=resolved_tok)
    thread_verified, current_status = _verify_thread_read_only(
        driver, repo, number, validated_tid, config=config, token=resolved_tok,
    )

    prerequisites: dict[str, Any] = {
        "protocol": config.protocol,
        "api_base": config.api_base,
        "config_source": config.source,
        "project": config.project,
        "credentials_verified": True,
        "target_reachable": True,
        "state": str(pr_status.get("state") or ""),
        "head_sha": _extract_head_sha(pr_status),
    }
    if resolved_tok is not None and resolved_tok.auth_kind:
        prerequisites["auth_kind"] = resolved_tok.auth_kind
    if thread_verified is not None:
        prerequisites["thread_verified"] = thread_verified
        if current_status:
            prerequisites["current_thread_status"] = current_status

    args.repo = repo
    args.number = number
    plan = build_mutation_dry_run(
        args,
        extra_step_fields={
            "protocol": config.protocol,
            "api_base": config.api_base,
            "thread_id": validated_tid,
            "resolved": resolved,
            "target_status": target_status,
            "planned_payload": planned_payload,
            "prerequisites": prerequisites,
        },
    )
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0


__all__ = [
    "execute_comment_dry_run",
    "execute_review_dry_run",
    "execute_thread_resolution_dry_run",
]
