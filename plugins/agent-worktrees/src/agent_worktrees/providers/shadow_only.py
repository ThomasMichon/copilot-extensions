"""Opt-in, default-off fail-closed write fencing across PR providers."""

from __future__ import annotations

import os
from collections.abc import Callable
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
    """Validate an explicit ``pr.shadow_only`` boolean setting."""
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
    """Resolve the active target repository's PR policy, failing closed on resolution errors."""
    from .. import pr_config

    default_pr = (
        getattr(getattr(config, "default_repo", None), "pr", None)
        if config is not None
        else None
    )
    repo = (target_repo or "").strip()
    has_registry_surface = (
        hasattr(config, "repos")
        or getattr(config, "explicit_pr_target", None) is not None
    )
    if config is not None and repo and has_registry_surface:
        try:
            res = pr_config.resolve_repo_config_for_slug(config, repo)
        except Exception as exc:
            raise ProviderError(
                f"Failed to resolve target PR policy for {repo!r}: {exc}",
                transient=False,
            ) from exc
        if res.resolved and res.repo_config is not None:
            return res.repo_config.pr
        if res.error:
            raise ProviderError(
                f"Failed to resolve target PR policy for {repo!r}: {res.error}",
                transient=False,
            )
        repos_map = getattr(config, "repos", None)
        if isinstance(repos_map, dict):
            for repo_cfg in repos_map.values():
                pr_cfg = getattr(repo_cfg, "pr", None)
                repo_slug = str(getattr(pr_cfg, "repository", "") or "").strip()
                if repo_slug and repo_slug.casefold() == repo.casefold():
                    return pr_cfg
    return default_pr


def enforce_target_mutation_allowed(
    action: str,
    config: Any,
    target_repo: str | None = None,
    *,
    provider: str = "",
    vote: int | None = None,
) -> None:
    """Resolve the target repository's PR policy (failing closed) and enforce shadow_only."""
    resolved_pr = resolve_target_pr_policy(config, target_repo)
    default_pr = (
        getattr(getattr(config, "default_repo", None), "pr", None)
        if config is not None
        else None
    )
    effective_provider = (
        provider
        or getattr(resolved_pr, "provider", "")
        or getattr(default_pr, "provider", "")
        or "gitea"
    )
    enforce_mutation_allowed(
        action,
        provider=effective_provider,
        shadow_only=bool(getattr(resolved_pr, "shadow_only", False)),
        vote=vote,
    )


def pr_ready_shadow_preflight(
    record: Any,
    config: Any,
    *,
    base: dict[str, Any],
    pr_number: int | None = None,
    target_repo: str | None = None,
    pr_to_dict: Callable[[Any], dict[str, Any]],
    selected_pr: Any = None,
) -> dict[str, Any] | None:
    """Refuse ``pr_ready`` before reconciliation or credential acquisition."""
    prcfg = config.default_repo.pr
    if selected_pr is not None:
        candidate = selected_pr
    else:
        selected = (
            next((p for p in record.prs if p.number == pr_number), None)
            if pr_number is not None
            else record.active_pr()
        )
        candidate = selected if selected is not None else record.active_pr()
    repo = target_repo or (candidate.repo if candidate is not None else "") or record.repo or ""
    provider_name = (
        (candidate.provider if candidate is not None else "")
        or getattr(prcfg, "provider", "")
        or "gitea"
    )
    try:
        resolved_pr = resolve_target_pr_policy(config, repo)
        provider_name = (
            (candidate.provider if candidate is not None else "")
            or getattr(resolved_pr, "provider", "")
            or getattr(prcfg, "provider", "")
            or "gitea"
        )
        enforce_mutation_allowed(
            "mark_ready" if selected_pr is not None else "pr_ready",
            provider=provider_name,
            shadow_only=bool(getattr(resolved_pr, "shadow_only", False)),
        )
    except ProviderError as exc:
        out: dict[str, Any] = {**base}
        if candidate is not None:
            out.update(pr_to_dict(candidate))
        if repo:
            out["repo"] = repo
        out["provider"] = provider_name
        out["error"] = str(exc)
        return out
    return None


def pr_abandon_shadow_preflight(
    record: Any,
    config: Any,
    *,
    base: dict[str, Any],
    pr_number: int | None = None,
    target_repo: str | None = None,
    selected_pr: Any = None,
) -> dict[str, Any] | None:
    """Refuse ``pr-abandon --confirm`` before reconciliation or credential acquisition."""
    prcfg = config.default_repo.pr
    if selected_pr is not None:
        candidate = selected_pr
    else:
        selected = (
            next((p for p in record.prs if p.number == pr_number), None)
            if pr_number is not None
            else record.active_pr()
        )
        candidate = selected if selected is not None else record.active_pr()
    repo = target_repo or (candidate.repo if candidate is not None else "") or record.repo or ""
    provider_name = (
        (candidate.provider if candidate is not None else "")
        or getattr(prcfg, "provider", "")
        or "gitea"
    )
    try:
        resolved_pr = resolve_target_pr_policy(config, repo)
        provider_name = (
            (candidate.provider if candidate is not None else "")
            or getattr(resolved_pr, "provider", "")
            or getattr(prcfg, "provider", "")
            or "gitea"
        )
        enforce_mutation_allowed(
            "close_pull",
            provider=provider_name,
            shadow_only=bool(getattr(resolved_pr, "shadow_only", False)),
        )
    except ProviderError as exc:
        out: dict[str, Any] = {**base}
        if repo:
            out["repo"] = repo
        if candidate is not None and candidate.number is not None:
            out["number"] = candidate.number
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
    default_pr = getattr(getattr(config, "default_repo", None), "pr", None)
    try:
        resolved_pr = resolve_target_pr_policy(config, repo)
        provider_name = (
            active.provider
            or getattr(resolved_pr, "provider", "")
            or getattr(default_pr, "provider", "")
            or "gitea"
        )
        enforce_mutation_allowed(
            "pr_nudge",
            provider=provider_name,
            shadow_only=bool(getattr(resolved_pr, "shadow_only", False)),
        )
    except ProviderError as exc:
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
    default_pr = getattr(getattr(config, "default_repo", None), "pr", None)
    try:
        resolved_pr = resolve_target_pr_policy(config, repo)
        provider_name = (
            active.provider
            or getattr(resolved_pr, "provider", "")
            or getattr(default_pr, "provider", "")
            or "gitea"
        )
        enforce_mutation_allowed(
            "resolve_threads",
            provider=provider_name,
            shadow_only=bool(getattr(resolved_pr, "shadow_only", False)),
        )
    except ProviderError as exc:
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


def _pr_config_may_fork(prcfg: Any) -> bool:
    """Return True when base ``pr.fork.enabled`` or any ``pr.roles.*`` override enables forks."""
    if prcfg is None:
        return False
    base_fork = getattr(prcfg, "fork", None)
    if bool(getattr(base_fork, "enabled", False)):
        return True
    roles = getattr(prcfg, "roles", None)
    if isinstance(roles, dict):
        for role_override in roles.values():
            rf = getattr(role_override, "fork", None)
            if bool(getattr(rf, "enabled", False)):
                return True
    return False


def pr_create_shadow_preflight(
    config: Any,
    target_repo: str | None,
    *,
    worktree_id: str,
    open_pr: bool | None,
    dry_run: bool,
    base: dict[str, Any],
    new: bool = False,
    branch: str | None = None,
) -> dict[str, Any] | None:
    """Enforce shadow_only for ``create_pr`` using the actual destination's PR policy."""
    if dry_run:
        return None
    caller_pr = getattr(getattr(config, "default_repo", None), "pr", None)
    if _pr_config_may_fork(caller_pr):
        fork_block = pr_fork_shadow_preflight(config, (target_repo or "").strip(), base=base)
        if fork_block is not None:
            return fork_block
    want_open = bool(getattr(caller_pr, "auto_open", False)) if open_pr is None else open_pr
    if not want_open:
        return None
    dest_repo = (target_repo or "").strip()
    if not dest_repo and not new and worktree_id:
        try:
            from .. import pr_ops, tracking

            rec = pr_ops._load_record_or_none(worktree_id)
            if rec is not None:
                prs = getattr(rec, "prs", None)
                if branch:
                    if isinstance(prs, list):
                        matched = next(
                            (
                                p for p in prs
                                if p.branch == branch and not tracking._pr_is_terminal(p)
                            ),
                            None,
                        )
                    else:
                        active = rec.active_pr()
                        matched = (
                            active
                            if active is not None
                            and not tracking._pr_is_terminal(active)
                            and active.branch == branch
                            else None
                        )
                    if matched is not None and matched.repo:
                        dest_repo = matched.repo.strip()
                else:
                    active = rec.active_pr()
                    if active is not None and not tracking._pr_is_terminal(active) and active.repo:
                        dest_repo = active.repo.strip()
        except Exception:
            dest_repo = ""
    try:
        dest_pr = resolve_target_pr_policy(config, dest_repo)
    except ProviderError as exc:
        return {**base, "error": str(exc)}
    try:
        enforce_mutation_allowed(
            "create_pr",
            provider=getattr(dest_pr, "provider", "") or "gitea",
            shadow_only=bool(getattr(dest_pr, "shadow_only", False)),
        )
    except ShadowOnlyMutationBlockedError as exc:
        return {**base, "error": str(exc)}
    return None


def pr_fork_shadow_preflight(
    config: Any,
    target_repo: str,
    *,
    base: dict[str, Any],
) -> dict[str, Any] | None:
    """Refuse fork bootstrap before credential lookup or POST /repos/<repo>/forks."""
    try:
        dest_pr = resolve_target_pr_policy(config, target_repo)
        enforce_mutation_allowed(
            "ensure_fork",
            provider=getattr(dest_pr, "provider", "") or "github",
            shadow_only=bool(getattr(dest_pr, "shadow_only", False)),
        )
    except ProviderError as exc:
        return {**base, "error": str(exc)}
    return None


__all__ = [
    "SHADOW_ONLY_ENV",
    "SHADOW_ONLY_ERROR_CODE",
    "ShadowOnlyMutationBlockedError",
    "enforce_ado_mutation_allowed",
    "enforce_mutation_allowed",
    "enforce_target_mutation_allowed",
    "is_shadow_only_enabled",
    "parse_shadow_only_flag",
    "pr_abandon_shadow_preflight",
    "pr_create_shadow_preflight",
    "pr_fork_shadow_preflight",
    "pr_nudge_shadow_preflight",
    "pr_ready_shadow_preflight",
    "pr_threads_shadow_preflight",
    "resolve_target_pr_policy",
]
