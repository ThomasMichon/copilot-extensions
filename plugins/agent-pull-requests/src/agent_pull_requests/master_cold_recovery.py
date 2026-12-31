"""Bounded cold-start recovery and refresh-hint orchestration for federated PR reads."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any, TypeVar

T = TypeVar("T")

DEFAULT_COLD_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.0)
COLD_RETRYABLE_CODES: frozenset[str] = frozenset({
    "master_pr_not_found",
    "master_pr_facts_unavailable",
    "master_pr_observation_error",
    "master_inventory_incomplete",
})


def has_fresh_single_pr_facts(
    entry: dict[str, Any] | None, *, ref_now: float, max_age_seconds: int,
) -> bool:
    """Return True iff ``entry`` carries fresh, error-free facts for one PR."""
    if not isinstance(entry, dict) or entry.get("error"):
        return False
    facts = entry.get("facts")
    if not isinstance(facts, dict):
        return False
    if bool(facts.get("merged", False)):
        return True
    observed = entry.get("observed_at")
    return (
        isinstance(observed, (int, float))
        and not isinstance(observed, bool)
        and ref_now - float(observed) <= max_age_seconds
    )


def fetch_with_cold_recovery(
    *,
    fetch_once: Callable[[float | None], T],
    send_hint: Callable[[float | None], Any],
    refresh_hint_supported: bool,
    retry_delays: Sequence[float],
    timeout_seconds: float,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    error_type: type[Exception],
    make_error: Callable[[str, str, bool, bool], Exception],
) -> T:
    """Run ``fetch_once``; on cold retryable misses against hint-capable masters, trigger one
    bounded ``refresh-hint`` and re-query within a single shared recovery budget."""
    try:
        return fetch_once(None)
    except error_type as first_err:
        code = str(getattr(first_err, "code", ""))
        retryable = bool(getattr(first_err, "retryable", False))
        if (
            code not in COLD_RETRYABLE_CODES
            or not retryable
            or not refresh_hint_supported
            or not retry_delays
        ):
            raise
        budget_deadline = monotonic() + min(4.0, timeout_seconds * 0.4)
        hint_sent = False
        try:
            send_hint(budget_deadline)
            hint_sent = True
        except error_type:
            pass
        if not hint_sent:
            raise
        last_err = first_err
        for delay in retry_delays:
            remaining = budget_deadline - monotonic()
            if remaining <= 0:
                break
            wait_s = min(delay, remaining * 0.5)
            if wait_s > 0:
                sleep(wait_s)
            if monotonic() >= budget_deadline:
                break
            try:
                return fetch_once(budget_deadline)
            except error_type as retry_err:
                last_err = retry_err
                r_code = str(getattr(retry_err, "code", ""))
                r_retryable = bool(getattr(retry_err, "retryable", False))
                if r_code not in COLD_RETRYABLE_CODES or not r_retryable:
                    raise make_error(
                        r_code, str(getattr(retry_err, "detail", "")), r_retryable, True,
                    ) from None
        raise make_error(
            str(getattr(last_err, "code", "")),
            str(getattr(last_err, "detail", "")),
            True,
            True,
        ) from None
