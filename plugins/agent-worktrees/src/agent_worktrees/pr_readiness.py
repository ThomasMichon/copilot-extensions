"""Explicit-target draft readiness, separate from tracked hold release."""
from __future__ import annotations

from typing import Any

from .config import Config

SCHEMA = "agent-worktrees.pr-ready"


def outcome(repo: str, number: int, *, provider: str | None = None,
            status: str = "not-attempted", error: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {
        "schema": SCHEMA, "version": 1, "repo": repo, "number": number,
        "provider": provider, "ok": status == "confirmed",
        "actions": {"draft": {"status": status}},
    }
    if error:
        result["error"] = error
    return result


def ready(config: Config, repo: str, number: int) -> dict[str, Any]:
    """Resolve the target's policy and invoke only its supported provider owner."""
    from . import pr_config, providers

    if not repo or type(number) is not int or number < 1:
        return outcome(repo, number, error="Readiness needs a target and positive PR number")
    resolution = pr_config.resolve_repo_config_for_slug(config, repo)
    if not resolution.resolved or resolution.repo_config is None:
        return outcome(repo, number, error=resolution.error or "Readiness needs a registered PR target")
    policy = resolution.repo_config.pr
    if not policy.enabled or policy.provider not in ("azure-devops", "github"):
        return outcome(repo, number, provider=policy.provider,
                       error="Selected target does not support draft-ready")
    from .providers.shadow_only import (
        ShadowOnlyMutationBlockedError,
        enforce_mutation_allowed,
    )
    try:
        enforce_mutation_allowed(
            "draft_ready",
            provider=policy.provider,
            shadow_only=bool(getattr(policy, "shadow_only", False)),
        )
    except ShadowOnlyMutationBlockedError as exc:
        return outcome(repo, number, provider=policy.provider, error=str(exc))
    provider = providers.get_provider(policy.provider)
    if policy.provider == "github":
        from .providers.github import GitHubProvider
        from .providers.github_readiness import ready as github_ready

        if not isinstance(provider, GitHubProvider):
            return outcome(repo, number, provider=policy.provider,
                           error="Selected provider does not support draft-ready")
        token = providers.account_token_for_slug(repo, policy)
        return github_ready(provider, repo, number, api_base=policy.api_base, token=token)
    operation = getattr(provider, "ready_pull", None)
    if not callable(operation):
        return outcome(repo, number, provider=policy.provider,
                       error="Selected provider does not support draft-ready")
    token = providers.account_token_for_slug(repo, policy)
    return dict(operation(repo, number, api_base=policy.api_base, token=token))
