"""Explicit selected-thread admission and its additive native wire contract."""

from __future__ import annotations

import re
from typing import Any

from .config import Config

SCHEMA = "agent-worktrees.pr-thread-resolve"
_SIGNED_INT_RE = re.compile(r"^[+-]?[0-9]+$")
_GITHUB_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_+/=-]{2,128}$")


def parse_thread_id(raw: str) -> int | str:
    """Parse CLI --thread values: integer literals stay int; opaque node IDs stay str."""
    if _SIGNED_INT_RE.fullmatch(raw) is not None:
        return int(raw)
    return raw


def is_valid_github_thread_id(value: object) -> bool:
    """True for opaque GitHub GraphQL node IDs; rejects bare numeric display indexes."""
    return (
        isinstance(value, str)
        and _GITHUB_NODE_ID_RE.fullmatch(value) is not None
        and _SIGNED_INT_RE.fullmatch(value) is None
    )


def outcome(repo: str, number: int, thread: int | str, operation_id: str,
            expected_candidate: str, expected_thread: str, *, provider: str | None = None,
            actor: str | None = None, status: str = "not-attempted", reason: str = "admission-refused",
            error: str = "", observed_candidate: dict[str, Any] | None = None,
            observed_thread: dict[str, Any] | None = None, reopening: bool = False) -> dict[str, Any]:
    """Keep the original selection and independent evidence on every outcome."""
    return {
        "schema": "agent-worktrees.pr-thread-reopen" if reopening else SCHEMA,
        "version": 1, "repo": repo, "number": number,
        "thread": thread, "operation_id": operation_id, "provider": provider,
        "actor": actor, "ok": status == "confirmed", "reason": reason, "error": error,
        "expected_candidate": expected_candidate, "expected_thread": expected_thread,
        "observed_candidate": observed_candidate, "observed_thread": observed_thread,
        "actions": {"reopening" if reopening else "resolution": {"status": status}},
    }


def validate(repo: str, number: int, thread: int | str, operation_id: str,
             expected_candidate: str, expected_thread: str, *,
             provider: str | None = None) -> None:
    """Reject bulk selection, display indexes and unbounded operation identities."""
    valid_number = type(number) is int and 0 < number <= 2**63 - 1
    valid_int_thread = type(thread) is int and 0 < thread <= 2**63 - 1
    valid_gh_thread = is_valid_github_thread_id(thread)
    if not isinstance(repo, str) or not repo.strip() or not valid_number:
        raise ValueError("Selected resolution requires a target and positive native PR/thread IDs")
    if provider == "azure-devops":
        if not valid_int_thread:
            raise ValueError("Azure DevOps selected resolution requires a positive numeric native thread ID")
    elif provider == "github":
        if not valid_gh_thread:
            raise ValueError(
                "GitHub selected resolution requires an opaque native GraphQL thread node ID, "
                "not a numeric display index"
            )
    elif not (valid_int_thread or valid_gh_thread):
        raise ValueError("Selected resolution requires a target and positive native PR/thread IDs")
    if (
        not isinstance(operation_id, str)
        or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", operation_id) is None
        or any(not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None
               for value in (expected_candidate, expected_thread))
    ):
        raise ValueError("Selected resolution requires exact fingerprints and a bounded operation ID")


def resolve(config: Config, repo: str, number: int, thread: int | str, *, operation_id: str,
            expected_candidate: str, expected_thread: str,
            reopening: bool = False) -> dict[str, Any]:
    """Use only the selected enabled target's optional provider operation."""
    from . import pr_config, providers

    fields = (repo, number, thread, operation_id, expected_candidate, expected_thread)
    def result(**kwargs: Any) -> dict[str, Any]:
        return outcome(*fields, reopening=reopening, **kwargs)

    name = "thread-reopen" if reopening else "thread-resolve"
    try:
        validate(*fields)
    except ValueError as exc:
        return result(reason="invalid-input", error=str(exc))
    resolution = pr_config.resolve_repo_config_for_slug(config, repo)
    if not resolution.resolved or resolution.repo_config is None:
        return result(reason="target-unavailable",
                       error=resolution.error or "Selected resolution needs a registered PR target")
    policy = resolution.repo_config.pr
    if not policy.enabled or policy.provider not in ("azure-devops", "github"):
        return result(provider=policy.provider, reason="unsupported",
                      error=f"Selected target does not support {name}")
    try:
        validate(*fields, provider=policy.provider)
    except ValueError as exc:
        return result(provider=policy.provider, reason="invalid-input", error=str(exc))
    from .providers.shadow_only import (
        ShadowOnlyMutationBlockedError,
        enforce_mutation_allowed,
    )
    try:
        enforce_mutation_allowed(
            name,
            provider=policy.provider,
            shadow_only=bool(getattr(policy, "shadow_only", False)),
        )
    except ShadowOnlyMutationBlockedError as exc:
        return result(provider=policy.provider, reason="preflight-refused", error=str(exc))
    provider = providers.get_provider(policy.provider)
    if policy.provider == "github":
        from .providers.github import GitHubProvider
        from .providers.github_thread_resolution import resolve as github_resolve

        if not isinstance(provider, GitHubProvider) or not isinstance(thread, str):
            return result(provider=policy.provider, reason="unsupported",
                          error=f"Selected provider does not support {name}")
        token = providers.account_token_for_slug(repo, policy)
        return github_resolve(
            provider, repo, number, thread, operation_id=operation_id,
            expected_candidate=expected_candidate, expected_thread=expected_thread,
            api_base=policy.api_base, token=token, reopening=reopening,
        )
    operation = getattr(provider, "reopen_selected_thread" if reopening else "resolve_selected_thread", None)
    if not callable(operation):
        return result(provider=policy.provider, reason="unsupported",
                      error=f"Selected provider does not support {name}")
    token = providers.account_token_for_slug(repo, policy)
    return dict(operation(
        repo, number, thread, operation_id=operation_id,
        expected_candidate=expected_candidate, expected_thread=expected_thread,
        api_base=policy.api_base, token=token,
    ))
