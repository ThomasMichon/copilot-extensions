"""Opt-in, default-off fail-closed write fencing across PR providers."""

from __future__ import annotations

from collections.abc import Callable
import os
from typing import Any

from .base import ProviderError

SHADOW_ONLY_ENV = "AGENT_PULL_REQUESTS_SHADOW_ONLY"
SHADOW_ONLY_ERROR_CODE = "shadow_only_mutation_blocked"


class ShadowOnlyMutationBlockedError(ProviderError):
    """Fail-closed permanent refusal when shadow_only blocks an outbound mutation."""

    def __init__(
        self,
        action: str,
        *,
        provider: str = "azure-devops",
        vote: int | None = None,
    ) -> None:
        self.code = SHADOW_ONLY_ERROR_CODE
        self.action = action
        self.provider = provider
        self.vote = vote
        detail = f" (vote={vote})" if vote is not None else ""
        super().__init__(
            f"{SHADOW_ONLY_ERROR_CODE}: {provider} {action}{detail} blocked in shadow_only mode",
            transient=False,
        )


def parse_shadow_only_flag(raw: object) -> bool:
    """Validate an optional ``pr.shadow_only`` boolean setting (default False)."""
    if raw is None:
        return False
    if type(raw) is not bool:
        raise ValueError("pr.shadow_only must be a boolean")
    return raw


def is_shadow_only_enabled(*, shadow_only: bool = False) -> bool:
    """Return True when shadow_only is explicitly enabled or set via environment."""
    if type(shadow_only) is not bool:
        raise ValueError("shadow_only must be a boolean")
    if shadow_only:
        return True
    raw = os.environ.get(SHADOW_ONLY_ENV, "").strip().lower()
    if not raw or raw in {"0", "false", "no", "off"}:
        return False
    return True


def enforce_mutation_allowed(
    action: str,
    *,
    provider: str,
    shadow_only: bool = False,
    vote: int | None = None,
) -> None:
    """Block outbound provider mutations before any credential lookup or HTTP call."""
    if is_shadow_only_enabled(shadow_only=shadow_only):
        raise ShadowOnlyMutationBlockedError(action, provider=provider, vote=vote)


def enforce_ado_mutation_allowed(
    action: str,
    *,
    shadow_only: bool = False,
    vote: int | None = None,
) -> None:
    """Block outbound ADO mutations before any credential lookup or HTTP call."""
    enforce_mutation_allowed(
        action, provider="azure-devops", shadow_only=shadow_only, vote=vote,
    )


def resolve_target_pr_policy(config: Any, target_repo: str | None = None) -> Any:
    """Resolve the active target repository's PR policy, falling back to default_repo.pr only if unmatched."""
    from .. import pr_config

    default_pr = (
        getattr(getattr(config, "default_repo", None), "pr", None)
        if config is not None
        else None
    )
    repo = (target_repo or "").strip()
    if config is not None and repo:
        try:
            res = pr_config.resolve_repo_config_for_slug(config, repo)
        except Exception:
            res = None
        if res is not None and res.resolved and res.repo_config is not None:
            return res.repo_config.pr
        repos_map = getattr(config, "repos", None)
        if isinstance(repos_map, dict):
            for repo_cfg in repos_map.values():
                pr_cfg = getattr(repo_cfg, "pr", None)
                repo_slug = str(getattr(pr_cfg, "repository", "") or "").strip()
                if repo_slug and repo_slug.casefold() == repo.casefold():
                    return pr_cfg
    return default_pr


def pr_ready_shadow_preflight(
    record: Any,
    config: Any,
    *,
    base: dict[str, Any],
    pr_number: int | None = None,
    target_repo: str | None = None,
    pr_to_dict: Callable[[Any], dict[str, Any]],
) -> dict[str, Any] | None:
    """Refuse ``pr_ready`` before reconciliation acquires credentials or calls the provider."""
    prcfg = config.default_repo.pr
    selected = (
        next((p for p in record.prs if p.number == pr_number), None)
        if pr_number is not None
        else record.active_pr()
    )
    candidate = selected if selected is not None else record.active_pr()
    repo = target_repo or (candidate.repo if candidate is not None else "") or record.repo or ""
    resolved_pr = resolve_target_pr_policy(config, repo)
    provider_name = (
        (candidate.provider if candidate is not None else "")
        or getattr(resolved_pr, "provider", "")
        or getattr(prcfg, "provider", "")
        or "gitea"
    )
    effective_shadow = bool(getattr(resolved_pr, "shadow_only", False))
    try:
        enforce_mutation_allowed(
            "pr_ready",
            provider=provider_name,
            shadow_only=effective_shadow,
        )
    except ShadowOnlyMutationBlockedError as exc:
        out: dict[str, Any] = {**base}
        if candidate is not None:
            out.update(pr_to_dict(candidate))
        if repo:
            out["repo"] = repo
        out["provider"] = provider_name
        out["error"] = str(exc)
        return out
    return None


def pr_nudge_shadow_preflight(
    record: Any,
    config: Any,
    *,
    base: dict[str, Any],
) -> dict[str, Any] | None:
    """Refuse ``pr_nudge`` before reconciliation acquires credentials or calls the provider."""
    from .. import tracking

    active = record.active_pr()
    if active is None or tracking._pr_is_terminal(active):
        return None
    repo = active.repo or (record.repo or "")
    resolved_pr = resolve_target_pr_policy(config, repo)
    default_pr = getattr(getattr(config, "default_repo", None), "pr", None)
    provider_name = (
        active.provider
        or getattr(resolved_pr, "provider", "")
        or getattr(default_pr, "provider", "")
        or "gitea"
    )
    effective_shadow = bool(getattr(resolved_pr, "shadow_only", False))
    try:
        enforce_mutation_allowed(
            "pr_nudge",
            provider=provider_name,
            shadow_only=effective_shadow,
        )
    except ShadowOnlyMutationBlockedError as exc:
        out: dict[str, Any] = {
            **base,
            "has_pr": active.number is not None,
            "supported": False,
            "requested": False,
            "error": str(exc),
        }
        if active.number is not None:
            out["number"] = active.number
        if repo:
            out["repo"] = repo
        return out
    return None


def pr_threads_shadow_preflight(
    record: Any,
    config: Any,
    *,
    base: dict[str, Any],
) -> dict[str, Any] | None:
    """Refuse ``pr_threads(..., resolve=True)`` before credential lookup or provider access."""
    active = record.active_pr()
    if active is None or active.number is None:
        return None
    repo = active.repo or (record.repo or "")
    resolved_pr = resolve_target_pr_policy(config, repo)
    default_pr = getattr(getattr(config, "default_repo", None), "pr", None)
    provider_name = (
        active.provider
        or getattr(resolved_pr, "provider", "")
        or getattr(default_pr, "provider", "")
        or "gitea"
    )
    effective_shadow = bool(getattr(resolved_pr, "shadow_only", False))
    try:
        enforce_mutation_allowed(
            "resolve_threads",
            provider=provider_name,
            shadow_only=effective_shadow,
        )
    except ShadowOnlyMutationBlockedError as exc:
        msg = str(exc)
        return {
            **base,
            "has_pr": True,
            "number": active.number,
            "repo": repo,
            "supported": False,
            "resolved": False,
            "threads": [],
            "active_count": 0,
            "reason": msg,
            "resolve_error": msg,
            "error": msg,
        }
    return None


__all__ = [
    "SHADOW_ONLY_ENV",
    "SHADOW_ONLY_ERROR_CODE",
    "ShadowOnlyMutationBlockedError",
    "enforce_ado_mutation_allowed",
    "enforce_mutation_allowed",
    "is_shadow_only_enabled",
    "parse_shadow_only_flag",
    "pr_nudge_shadow_preflight",
    "pr_ready_shadow_preflight",
    "pr_threads_shadow_preflight",
    "resolve_target_pr_policy",
]
