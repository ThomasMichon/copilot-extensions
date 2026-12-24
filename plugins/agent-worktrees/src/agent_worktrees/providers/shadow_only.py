"""Opt-in, default-off fail-closed write fencing across PR providers."""

from __future__ import annotations

import os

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


__all__ = [
    "SHADOW_ONLY_ENV",
    "SHADOW_ONLY_ERROR_CODE",
    "ShadowOnlyMutationBlockedError",
    "enforce_ado_mutation_allowed",
    "enforce_mutation_allowed",
    "is_shadow_only_enabled",
    "parse_shadow_only_flag",
]
