"""Explicit candidate-fenced PR comment and review admission with native receipts."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from .config import Config
from .providers.base import reject_copilot_mention

COMMENT_SCHEMA = "agent-worktrees.pr-comment"
REVIEW_SCHEMA = "agent-worktrees.pr-review"
VALID_EVENTS = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_OP_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def outcome(
    kind: str,
    repo: str,
    number: int,
    expected_head: str,
    operation_id: str,
    *,
    event: str = "",
    provider: str | None = None,
    actor: str | None = None,
    status: str = "not-attempted",
    reason: str = "admission-refused",
    error: str = "",
    observed_head: str | None = None,
    receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the version-1 candidate-fenced comment or review outcome envelope."""
    is_review = kind == "review"
    payload: dict[str, Any] = {
        "schema": REVIEW_SCHEMA if is_review else COMMENT_SCHEMA,
        "version": 1,
        "repo": repo,
        "number": number,
        "operation_id": operation_id,
        "expected_head": expected_head,
        "observed_head": observed_head,
        "provider": provider,
        "actor": actor,
        "ok": status == "confirmed",
        "reason": reason,
        "error": error,
        "receipt": receipt,
        "actions": {"review" if is_review else "comment": {"status": status}},
    }
    if is_review:
        payload["event"] = event
    return payload


def _validate_common(
    repo: str, number: int, expected_head: str, operation_id: str,
) -> None:
    if (
        not isinstance(repo, str)
        or not repo.strip()
        or "/" not in repo
        or type(number) is not int
        or not (0 < number <= 2**63 - 1)
    ):
        raise ValueError("Target feedback requires an explicit owner/repo and positive PR number")
    if not isinstance(expected_head, str) or _FULL_SHA_RE.fullmatch(expected_head) is None:
        raise ValueError("Target feedback requires a full lowercase Git commit SHA for --expected-head")
    if not isinstance(operation_id, str) or _OP_ID_RE.fullmatch(operation_id) is None:
        raise ValueError("Target feedback requires a bounded --operation-id ([A-Za-z0-9_.:-]{1,128})")


def validate_comment(
    repo: str, number: int, expected_head: str, operation_id: str, body: str,
) -> None:
    """Validate explicit comment inputs before target resolution or network IO."""
    _validate_common(repo, number, expected_head, operation_id)
    if not isinstance(body, str) or not body.strip() or "\0" in body:
        raise ValueError("Explicit PR comment requires a nonblank UTF-8 body without NUL bytes")


def validate_review(
    repo: str, number: int, expected_head: str, operation_id: str, event: str, body: str,
) -> str:
    """Validate explicit review inputs and return canonical event name."""
    _validate_common(repo, number, expected_head, operation_id)
    canonical = event.strip().upper() if isinstance(event, str) else ""
    if canonical not in VALID_EVENTS:
        raise ValueError(
            f"Explicit PR review requires --event in {VALID_EVENTS}; got {event!r}"
        )
    if not isinstance(body, str) or "\0" in body:
        raise ValueError("Explicit PR review body must be valid UTF-8 without NUL bytes")
    if canonical in ("COMMENTED", "CHANGES_REQUESTED") and not body.strip():
        raise ValueError(f"Explicit PR review with --event {canonical} requires a nonblank body")
    return canonical


def post_comment(
    config: Config,
    repo: str,
    number: int,
    *,
    expected_head: str,
    operation_id: str,
    body: str,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Post one candidate-fenced PR comment with native receipt readback."""
    from . import pr_config, providers

    def result(**kwargs: Any) -> dict[str, Any]:
        return outcome("comment", repo, number, expected_head, operation_id, **kwargs)

    try:
        validate_comment(repo, number, expected_head, operation_id, body)
    except ValueError as exc:
        return result(reason="invalid-input", error=str(exc))

    resolution = pr_config.resolve_repo_config_for_slug(config, repo)
    if not resolution.resolved or resolution.repo_config is None:
        return result(
            reason="target-unavailable",
            error=resolution.error or "Explicit PR comment needs a registered PR target",
        )
    policy = resolution.repo_config.pr
    if not policy.enabled or policy.provider not in ("github", "gitea"):
        return result(
            provider=policy.provider,
            reason="unsupported",
            error="Selected target does not support comment-post",
        )

    if policy.provider == "github":
        try:
            reject_copilot_mention(body, what="pr-author-comment")
        except Exception as exc:
            return result(provider=policy.provider, reason="invalid-input", error=str(exc))

    from .providers.shadow_only import (
        ShadowOnlyMutationBlockedError,
        enforce_mutation_allowed,
    )
    try:
        enforce_mutation_allowed(
            "comment_post",
            provider=policy.provider,
            shadow_only=policy.shadow_only,
        )
    except ShadowOnlyMutationBlockedError as exc:
        return result(
            provider=policy.provider,
            reason="preflight-refused",
            error=str(exc),
        )

    provider = providers.get_provider(policy.provider)
    token: str | None = None
    token_error = ""
    try:
        token = providers.account_token_for_slug(repo, policy)
    except Exception as exc:
        token_error = str(exc)
    if policy.provider == "github":
        from .providers.github import GitHubProvider
        from .providers.github_feedback import post_comment as github_post_comment

        if not isinstance(provider, GitHubProvider):
            return result(provider=policy.provider, reason="unsupported",
                          error="Selected provider does not support comment-post")
        return github_post_comment(
            provider, repo, number,
            expected_head=expected_head, operation_id=operation_id, body=body,
            api_base=policy.api_base, token=token, token_error=token_error,
            state_dir=state_dir,
        )

    from .providers.gitea import GiteaProvider
    from .providers.gitea_feedback import post_comment as gitea_post_comment

    if not isinstance(provider, GiteaProvider):
        return result(provider=policy.provider, reason="unsupported",
                      error="Selected provider does not support comment-post")
    return gitea_post_comment(
        provider, repo, number,
        expected_head=expected_head, operation_id=operation_id, body=body,
        api_base=policy.api_base, token=token, token_error=token_error,
        state_dir=state_dir,
    )


def submit_review(
    config: Config,
    repo: str,
    number: int,
    *,
    expected_head: str,
    operation_id: str,
    event: str,
    body: str = "",
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Submit one candidate-fenced PR review with native receipt readback."""
    from . import pr_config, providers

    canonical = event.strip().upper() if isinstance(event, str) else ""

    def result(**kwargs: Any) -> dict[str, Any]:
        return outcome(
            "review", repo, number, expected_head, operation_id,
            event=canonical or str(event), **kwargs,
        )

    try:
        canonical = validate_review(repo, number, expected_head, operation_id, event, body)
    except ValueError as exc:
        return result(reason="invalid-input", error=str(exc))

    resolution = pr_config.resolve_repo_config_for_slug(config, repo)
    if not resolution.resolved or resolution.repo_config is None:
        return result(
            reason="target-unavailable",
            error=resolution.error or "Explicit PR review needs a registered PR target",
        )
    policy = resolution.repo_config.pr
    if not policy.enabled or policy.provider not in ("github", "gitea"):
        return result(
            provider=policy.provider,
            reason="unsupported",
            error="Selected target does not support review-submit",
        )

    if policy.provider == "github" and body:
        try:
            reject_copilot_mention(body, what="pr-author-review")
        except Exception as exc:
            return result(provider=policy.provider, reason="invalid-input", error=str(exc))

    from .providers.shadow_only import (
        ShadowOnlyMutationBlockedError,
        enforce_mutation_allowed,
    )
    try:
        enforce_mutation_allowed(
            "review_submit",
            provider=policy.provider,
            shadow_only=policy.shadow_only,
        )
    except ShadowOnlyMutationBlockedError as exc:
        return result(
            provider=policy.provider,
            reason="preflight-refused",
            error=str(exc),
        )

    provider = providers.get_provider(policy.provider)
    token: str | None = None
    token_error = ""
    try:
        token = providers.account_token_for_slug(repo, policy)
    except Exception as exc:
        token_error = str(exc)
    if policy.provider == "github":
        from .providers.github import GitHubProvider
        from .providers.github_feedback import submit_review as github_submit_review

        if not isinstance(provider, GitHubProvider):
            return result(provider=policy.provider, reason="unsupported",
                          error="Selected provider does not support review-submit")
        return github_submit_review(
            provider, repo, number,
            expected_head=expected_head, operation_id=operation_id,
            event=canonical, body=body,
            api_base=policy.api_base, token=token, token_error=token_error,
            state_dir=state_dir,
        )

    from .providers.gitea import GiteaProvider
    from .providers.gitea_feedback import submit_review as gitea_submit_review

    if not isinstance(provider, GiteaProvider):
        return result(provider=policy.provider, reason="unsupported",
                      error="Selected provider does not support review-submit")
    return gitea_submit_review(
        provider, repo, number,
        expected_head=expected_head, operation_id=operation_id,
        event=canonical, body=body,
        api_base=policy.api_base, token=token, token_error=token_error,
        state_dir=state_dir,
    )
