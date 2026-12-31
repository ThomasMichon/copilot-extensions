"""Explicit candidate-fenced, operator-confirmed PR close with native receipts."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from .config import Config
from .providers.base import reject_copilot_mention

CLOSE_SCHEMA = "agent-worktrees.pr-close"

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$|^[0-9a-f]{64}$")
_OP_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


class ConfirmationRequiredError(ValueError):
    """Raised when explicit operator close confirmation (--confirm) is absent."""


def outcome(
    repo: str,
    number: int,
    expected_head: str,
    operation_id: str,
    *,
    provider: str | None = None,
    actor: str | None = None,
    close_status: str = "not-attempted",
    comment_status: str = "skipped",
    reason: str = "admission-refused",
    error: str = "",
    observed_head: str | None = None,
    receipt: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the version-1 candidate-fenced PR close outcome envelope."""
    return {
        "schema": CLOSE_SCHEMA,
        "version": 1,
        "repo": repo,
        "number": number,
        "operation_id": operation_id,
        "expected_head": expected_head,
        "observed_head": observed_head,
        "provider": provider,
        "actor": actor,
        "ok": close_status == "confirmed" and comment_status in ("skipped", "confirmed"),
        "reason": reason,
        "error": error,
        "receipt": receipt,
        "actions": {
            "comment": {"status": comment_status},
            "close": {"status": close_status},
        },
    }


def validate_close(
    repo: str,
    number: int,
    expected_head: str,
    operation_id: str,
    *,
    confirm: bool,
    comment: str | None = None,
) -> str | None:
    """Validate explicit PR close inputs before target resolution or network IO."""
    if not confirm:
        raise ConfirmationRequiredError(
            "Explicit PR close requires --confirm after operator approval; "
            "no remote close was attempted"
        )
    owner, sep, name = repo.strip().partition("/") if isinstance(repo, str) else ("", "", "")
    if (
        not owner
        or not sep
        or not name
        or "/" in name
        or type(number) is not int
        or not (0 < number <= 2**63 - 1)
    ):
        raise ValueError("Explicit PR close requires an explicit owner/repo and positive PR number")
    if not isinstance(expected_head, str) or _FULL_SHA_RE.fullmatch(expected_head) is None:
        raise ValueError("Explicit PR close requires a full lowercase Git commit SHA for --expected-head")
    if not isinstance(operation_id, str) or _OP_ID_RE.fullmatch(operation_id) is None:
        raise ValueError("Explicit PR close requires a bounded --operation-id ([A-Za-z0-9_.:-]{1,128})")
    if comment is None:
        return None
    if not isinstance(comment, str) or not comment.strip() or "\0" in comment:
        raise ValueError("Explicit PR close --comment must be a nonblank UTF-8 string without NUL bytes")
    return comment


def close_pull_request(
    config: Config,
    repo: str,
    number: int,
    *,
    expected_head: str,
    operation_id: str,
    confirm: bool,
    comment: str | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Close one explicit open PR with candidate fencing, ledger protection, and readback."""
    from . import pr_config, providers
    from .providers.azure_devops import AzureDevOpsProvider
    from .providers.gitea import GiteaProvider
    from .providers.github import GitHubProvider
    from .providers.pr_close_exec import (
        close_azure_devops,
        close_gitea,
        close_github,
    )

    comment_status = "skipped" if comment is None else "not-attempted"

    def result(**kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("comment_status", comment_status)
        return outcome(repo, number, expected_head, operation_id, **kwargs)

    try:
        validated_comment = validate_close(
            repo, number, expected_head, operation_id,
            confirm=confirm, comment=comment,
        )
    except ConfirmationRequiredError as exc:
        return result(reason="confirmation-required", error=str(exc))
    except ValueError as exc:
        return result(reason="invalid-input", error=str(exc))

    resolution = pr_config.resolve_repo_config_for_slug(config, repo)
    if not resolution.resolved or resolution.repo_config is None:
        return result(
            reason="target-unavailable",
            error=resolution.error or "Explicit PR close needs a registered PR target",
        )
    policy = resolution.repo_config.pr
    if not policy.enabled or policy.provider not in ("github", "gitea", "azure-devops"):
        return result(
            provider=policy.provider,
            reason="unsupported",
            error="Selected target does not support pr-close",
        )

    if policy.provider == "github" and validated_comment is not None:
        try:
            reject_copilot_mention(validated_comment, what="pr-author-close")
        except Exception as exc:
            return result(provider=policy.provider, reason="invalid-input", error=str(exc))

    from .providers.shadow_only import (
        ShadowOnlyMutationBlockedError,
        enforce_mutation_allowed,
    )
    try:
        enforce_mutation_allowed(
            "close_pr",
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
        if not isinstance(provider, GitHubProvider):
            return result(
                provider=policy.provider, reason="unsupported",
                error="Selected provider does not support pr-close",
            )
        return close_github(
            provider, repo, number,
            expected_head=expected_head, operation_id=operation_id,
            comment=validated_comment, api_base=policy.api_base,
            token=token, token_error=token_error, state_dir=state_dir,
        )

    if policy.provider == "gitea":
        if not isinstance(provider, GiteaProvider):
            return result(
                provider=policy.provider, reason="unsupported",
                error="Selected provider does not support pr-close",
            )
        return close_gitea(
            provider, repo, number,
            expected_head=expected_head, operation_id=operation_id,
            comment=validated_comment, api_base=policy.api_base,
            token=token, token_error=token_error, state_dir=state_dir,
        )

    if not isinstance(provider, AzureDevOpsProvider):
        return result(
            provider=policy.provider, reason="unsupported",
            error="Selected provider does not support pr-close",
        )
    return close_azure_devops(
        provider, repo, number,
        expected_head=expected_head, operation_id=operation_id,
        comment=validated_comment, api_base=policy.api_base,
        token=token, token_error=token_error, state_dir=state_dir,
    )
