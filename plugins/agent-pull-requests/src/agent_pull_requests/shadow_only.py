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
    """Validate an optional ``pr.shadow_only`` boolean setting (default False)."""
    if raw is None:
        return False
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
]
