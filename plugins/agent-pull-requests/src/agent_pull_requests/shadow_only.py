"""Opt-in, default-off fail-closed write fencing across PR providers."""

from __future__ import annotations

import os
from typing import Any

from .protocol_errors import ProtocolError

SHADOW_ONLY_ENV = "AGENT_PULL_REQUESTS_SHADOW_ONLY"
SHADOW_ONLY_ERROR_CODE = "shadow_only_mutation_blocked"


class ShadowOnlyMutationBlockedError(ProtocolError):
    """Fail-closed refusal raised before any auth or HTTP call in shadow_only mode."""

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


def effective_shadow_only(*flags: bool) -> bool:
    """Validate and combine explicit boolean shadow_only flags."""
    enabled = False
    for flag in flags:
        if type(flag) is not bool:
            raise ValueError("shadow_only must be a boolean")
        if flag:
            enabled = True
    return enabled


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
    """Refuse outbound provider mutations before any credential lookup or provider IO."""
    if is_shadow_only_enabled(shadow_only=shadow_only):
        raise ShadowOnlyMutationBlockedError(action, provider=provider, vote=vote)


def enforce_ado_mutation_allowed(
    action: str,
    *,
    shadow_only: bool = False,
    vote: int | None = None,
) -> None:
    """Refuse outbound ADO mutations before any credential lookup or provider IO."""
    enforce_mutation_allowed(
        action, provider="azure-devops", shadow_only=shadow_only, vote=vote,
    )


def enforce_driver_mutation(
    driver: Any,
    config: Any,
    action: str,
    *,
    vote: int | None = None,
) -> None:
    """Enforce shadow_only for a standalone protocol driver before readback or mutation."""
    enforce_mutation_allowed(
        action,
        provider=str(config.protocol),
        shadow_only=effective_shadow_only(
            bool(getattr(driver, "shadow_only", False)),
            bool(config.shadow_only),
        ),
        vote=vote,
    )


def _slug_from_remote_url(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip().rstrip("/")
    if not text:
        return ""
    if text.endswith(".git"):
        text = text[:-4]
    if "/_git/" in text:
        prefix, repo_name = text.rsplit("/_git/", 1)
        proj = prefix.rsplit("/", 1)[-1]
        return f"{proj}/{repo_name}" if proj and repo_name else repo_name
    if ":" in text and "://" not in text:
        text = text.split(":", 1)[1]
    elif "://" in text:
        text = text.split("://", 1)[1]
        if "/" in text:
            text = text.split("/", 1)[1]
    parts = [p for p in text.strip("/").split("/") if p]
    return "/".join(parts[-2:]) if len(parts) >= 2 else (parts[0] if parts else "")


def _shadow_only_from_config_file(path_raw: object, repo: str) -> tuple[str, bool]:
    from pathlib import Path

    if not isinstance(path_raw, str) or not path_raw.strip():
        return "", False
    config_path = Path(path_raw)
    if not config_path.is_file():
        return "", False
    import yaml

    try:
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return "", False
    if not isinstance(loaded, dict):
        return "", False
    candidates: list[dict[str, Any]] = []
    top_pr = loaded.get("pr")
    if isinstance(top_pr, dict):
        candidates.append(top_pr)
    repos = loaded.get("repos")
    if isinstance(repos, dict):
        repo_cf = repo.casefold()
        for key, entry in repos.items():
            if not isinstance(entry, dict):
                continue
            pr_sec = entry.get("pr")
            if not isinstance(pr_sec, dict):
                continue
            entry_repo = str(pr_sec.get("repository") or "").strip()
            remote_slugs = {
                _slug_from_remote_url(entry.get(fld)).casefold()
                for fld in ("remote_url", "url", "remote")
            }
            remote_slugs.discard("")
            if (
                key == "pr-worker"
                or (not repo_cf and len(repos) == 1)
                or (isinstance(key, str) and repo_cf and key.casefold() == repo_cf)
                or (entry_repo and repo_cf and entry_repo.casefold() == repo_cf)
                or (repo_cf and repo_cf in remote_slugs)
            ):
                candidates.append(pr_sec)
    provider = ""
    for pr_sec in candidates:
        p = str(pr_sec.get("provider") or "").strip()
        if p:
            provider = p
        if "shadow_only" in pr_sec and parse_shadow_only_flag(pr_sec["shadow_only"]):
            return provider, True
    return provider, False


def resolve_local_shadow_only(
    args: Any, provider: str = "", *, repo_override: str = "",
) -> tuple[str, bool]:
    """Resolve target repository ``(provider, shadow_only)`` from local config/env."""
    from pathlib import Path

    repo = (repo_override or str(getattr(args, "repo", "") or "")).strip()
    cfg_provider, cfg_shadow = _shadow_only_from_config_file(getattr(args, "config", None), repo)
    eff_provider = provider or cfg_provider
    if cfg_shadow:
        return eff_provider or "unknown", True
    from .repo_config import resolve_repo_config

    claimant = getattr(args, "claimant_dir", None)
    cwd = Path(claimant) if isinstance(claimant, str) and claimant.strip() else None
    try:
        resolved = resolve_repo_config(
            repo,
            cwd=cwd,
            protocol=eff_provider or None,
        )
    except ValueError as exc:
        if "shadow_only" in str(exc):
            raise
        return eff_provider or "unknown", False
    except OSError:
        return eff_provider or "unknown", False
    return str(resolved.protocol or eff_provider or "unknown"), bool(resolved.shadow_only)


_NATIVE_MUTATION_ACTIONS: dict[str, str] = {
    "close": "close_pr",
    "abandon": "close_pr",
    "ready": "mark_ready",
    "update": "update_pull",
    "nudge": "request_review",
    "resolve-thread": "resolve_thread",
    "reopen-thread": "reopen_thread",
    "comment": "comment-post",
    "review": "review-submit",
    "create": "create_pull",
    "merge": "merge_pull",
}


def preflight_native_mutation(
    args: Any,
    *,
    launch: list[str] | None = None,
) -> None:
    """Enforce shadow_only before native mutation dispatch or ledger admission."""
    cmd = str(getattr(args, "command", "") or "")
    action = _NATIVE_MUTATION_ACTIONS.get(cmd)
    if action is None:
        return
    if getattr(args, "dry_run", False):
        return
    if cmd == "create" and getattr(args, "no_open", False):
        return
    repo_override = ""
    if not str(getattr(args, "repo", "") or "").strip() and launch and not is_shadow_only_enabled():
        from . import worktree_author

        try:
            active_repo, _ = worktree_author.resolve_active_pr(
                args, launch, worktree_author._peer_run_kwargs(args),
            )
            repo_override = active_repo
        except Exception:
            repo_override = ""
    provider, local_shadow = resolve_local_shadow_only(args, repo_override=repo_override)
    vote: int | None = None
    if cmd == "review" and provider == "azure-devops":
        from .protocol_base import ADO_VERDICT_VOTE_CODES

        raw_event = getattr(args, "event", "")
        canonical = raw_event.strip().upper() if isinstance(raw_event, str) else ""
        vote = ADO_VERDICT_VOTE_CODES.get(canonical)
    enforce_mutation_allowed(
        action,
        provider=provider,
        shadow_only=local_shadow,
        vote=vote,
    )


__all__ = [
    "SHADOW_ONLY_ENV",
    "SHADOW_ONLY_ERROR_CODE",
    "ShadowOnlyMutationBlockedError",
    "effective_shadow_only",
    "enforce_ado_mutation_allowed",
    "enforce_driver_mutation",
    "enforce_mutation_allowed",
    "is_shadow_only_enabled",
    "parse_shadow_only_flag",
    "preflight_native_mutation",
    "resolve_local_shadow_only",
]
