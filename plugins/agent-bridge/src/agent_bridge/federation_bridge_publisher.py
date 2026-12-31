"""Spoke-side publisher for negotiated local bridge_inventory snapshots."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import httpx

from .federation_bridge_projection import (
    BridgeInventoryPublication,
    extract_source_ages,
    extract_source_timestamps,
    normalize_semantic_report,
)
from .federation_local_snapshot import local_bridge_inventory
from .federation_spoke_client import FederationSpokeClient

_DEFAULT_RENEW_INTERVAL_S = 15.0
_DEFAULT_FULL_REFRESH_INTERVAL_S = 60.0
_DEFAULT_ENQUEUE_RETRY_BACKOFF_S = 0.25


def app_has_route_path(routes: Any, target: str, *, prefix: str = "") -> bool:
    """Recursively check FastAPI routes (including _IncludedRouter wrappers) for *target*."""
    for route in routes or ():
        path = getattr(route, "path", None)
        if isinstance(path, str) and f"{prefix}{path}" == target:
            return True
        nested = getattr(route, "routes", None)
        if nested and app_has_route_path(nested, target, prefix=prefix):
            return True
        sub_router = getattr(route, "router", None) or getattr(route, "original_router", None)
        if sub_router is not None:
            ctx = getattr(route, "include_context", None)
            sub_prefix = f"{prefix}{getattr(ctx, 'prefix', '') or ''}"
            if app_has_route_path(getattr(sub_router, "routes", None), target, prefix=sub_prefix):
                return True
    return False


def _source_remaining_validity(src: dict[str, Any], sample_elapsed_s: float) -> float | None:
    budget = src.get("budget_s")
    if not (isinstance(budget, (int, float)) and not isinstance(budget, bool)):
        return None
    budget_f = float(budget)
    if budget_f <= 0.0:
        return None
    age = src.get("age_seconds")
    age_f = float(age) if isinstance(age, (int, float)) and not isinstance(age, bool) else 0.0
    return max(0.0, budget_f - max(0.0, age_f) - max(0.0, sample_elapsed_s))


def min_remaining_validity(report: dict[str, Any], sample_elapsed_s: float) -> float | None:
    """Return shortest remaining authoritative source freshness validity at publication time."""
    min_rem: float | None = None
    sources = report.get("sources")
    if isinstance(sources, dict):
        for name, src in sources.items():
            if not isinstance(src, dict):
                continue
            rem = _source_remaining_validity(src, sample_elapsed_s)
            if rem is not None:
                min_rem = rem if min_rem is None else min(min_rem, rem)
            if name == "worktrees" and isinstance(children := src.get("sources"), dict):
                for child in children.values():
                    if isinstance(child, dict) and child.get("authoritative") is not False:
                        child_rem = _source_remaining_validity(child, sample_elapsed_s)
                        if child_rem is not None:
                            min_rem = child_rem if min_rem is None else min(min_rem, child_rem)
    return min_rem


def effective_renew_interval(
    last_remaining_s: float | None,
    default_s: float,
) -> float:
    """Renew before the last published observation's shortest remaining validity expires.

    Once authoritative validity is already exhausted, fall back to the normal
    renewal interval instead of spinning on every tick (semantic changes still
    trigger an immediate full publication).
    """
    if last_remaining_s is None or last_remaining_s <= 0.0:
        return default_s
    return min(default_s, max(0.05, last_remaining_s * 0.5))


class BridgeInventoryPublisher:
    """Track semantic changes, remaining-validity lease renewals, and failure invalidation."""

    def __init__(
        self,
        client: FederationSpokeClient,
        *,
        renew_interval_s: float = _DEFAULT_RENEW_INTERVAL_S,
        full_refresh_interval_s: float = _DEFAULT_FULL_REFRESH_INTERVAL_S,
        enqueue_retry_backoff_s: float = _DEFAULT_ENQUEUE_RETRY_BACKOFF_S,
    ) -> None:
        self._client = client
        self.enabled = False
        self.renew_interval_s = renew_interval_s
        self.full_refresh_interval_s = full_refresh_interval_s
        self.enqueue_retry_backoff_s = enqueue_retry_backoff_s
        self._rev = 0
        self._prev_semantic: dict[str, Any] | None = None
        self._last_push_mono: float = 0.0
        self._last_full_push_mono: float = 0.0
        self._last_remaining_s: float | None = None
        self._last_error: str | None = None
        self._retry_after_mono: float | None = None
        self._sync_lock = asyncio.Lock()

    def attach(self, *, enabled: bool) -> None:
        self.enabled = enabled
        self._prev_semantic = None
        self._last_push_mono = 0.0
        self._last_full_push_mono = 0.0
        self._last_remaining_s = None
        self._last_error = None
        self._retry_after_mono = None

    def invalidate_baseline(self) -> None:
        """Force the next sync pass to send a full report (e.g. after Hub stale reap)."""
        self._prev_semantic = None
        self._last_full_push_mono = 0.0
        self._last_remaining_s = None
        self._retry_after_mono = None

    def retry_backoff_delay(self, now_mono: float) -> float:
        """Remaining retry backoff after an enqueue failure (0.0 when no retry is pending)."""
        if self._retry_after_mono is None:
            return 0.0
        return max(0.0, self._retry_after_mono - now_mono)

    def next_deadline_delay(self, now_mono: float, max_wait_s: float) -> float:
        """Return seconds until the next scheduled bridge-inventory renewal/refresh."""
        if not self.enabled or not self._client.connected:
            return min(max_wait_s, 0.25)
        if self._retry_after_mono is not None:
            return max(0.02, min(max_wait_s, self._retry_after_mono - now_mono))
        if self._prev_semantic is None:
            if self._last_error is not None:
                due = self._last_push_mono + min(self.renew_interval_s, max_wait_s)
                return max(0.05, min(max_wait_s, due - now_mono))
            return 0.0
        renew_interval = effective_renew_interval(self._last_remaining_s, self.renew_interval_s)
        due = self._last_push_mono + renew_interval
        if self.full_refresh_interval_s > 0.0:
            due = min(due, self._last_full_push_mono + self.full_refresh_interval_s)
        return max(0.02, min(max_wait_s, due - now_mono))

    def reset_epoch(self) -> None:
        self._rev = 0
        self._prev_semantic = None
        self._last_push_mono = 0.0
        self._last_full_push_mono = 0.0
        self._last_remaining_s = None
        self._last_error = None
        self._retry_after_mono = None

    async def sync(
        self,
        asgi_client: httpx.AsyncClient,
        *,
        generation: int,
        current_generation: Callable[[], int],
        force_full: bool = False,
    ) -> None:
        async with self._sync_lock:
            await self._sync_locked(
                asgi_client,
                generation=generation,
                current_generation=current_generation,
                force_full=force_full,
            )

    async def _sync_locked(
        self,
        asgi_client: httpx.AsyncClient,
        *,
        generation: int,
        current_generation: Callable[[], int],
        force_full: bool = False,
    ) -> None:
        if not self.enabled or not self._client.connected:
            return
        try:
            report, elapsed_s, sampled_at = await local_bridge_inventory(asgi_client)
        except Exception as exc:
            if generation != current_generation():
                return
            reason = type(exc).__name__
            self._last_push_mono = time.monotonic()
            if self._prev_semantic is not None or self._last_error != reason:
                next_rev = self._rev + 1
                pub = BridgeInventoryPublication(revision=next_rev, reason=reason)
                if self._client.enqueue_bridge_inventory(pub, action="remove"):
                    self._rev = next_rev
                    self._prev_semantic = None
                    self._last_remaining_s = None
                    self._last_error = reason
                    self._retry_after_mono = None
                else:
                    self._retry_after_mono = time.monotonic() + self.enqueue_retry_backoff_s
            return
        if generation != current_generation():
            return
        self._retry_after_mono = None
        semantic = normalize_semantic_report(report)
        remaining_s = min_remaining_validity(report, elapsed_s)
        full_refresh_due = (
            self.full_refresh_interval_s > 0.0
            and sampled_at - self._last_full_push_mono >= self.full_refresh_interval_s
        )
        if (
            force_full
            or full_refresh_due
            or self._prev_semantic is None
            or semantic != self._prev_semantic
        ):
            next_rev = self._rev + 1
            pub = BridgeInventoryPublication(
                revision=next_rev,
                report=report,
                sample_elapsed_s=elapsed_s,
            )
            if self._client.enqueue_bridge_inventory(pub, action="upsert", sampled_at=sampled_at):
                self._rev = next_rev
                self._prev_semantic = semantic
                self._last_push_mono = sampled_at
                self._last_full_push_mono = sampled_at
                self._last_remaining_s = remaining_s
                self._last_error = None
                self._retry_after_mono = None
            else:
                self._retry_after_mono = time.monotonic() + self.enqueue_retry_backoff_s
            return
        renew_interval = effective_renew_interval(self._last_remaining_s, self.renew_interval_s)
        if sampled_at - self._last_push_mono >= renew_interval:
            next_rev = self._rev + 1
            pub = BridgeInventoryPublication(
                revision=next_rev,
                lease_renew=True,
                sample_elapsed_s=elapsed_s,
                source_ages=extract_source_ages(report),
                source_timestamps=extract_source_timestamps(report) or None,
            )
            if self._client.enqueue_bridge_inventory(pub, action="upsert", sampled_at=sampled_at):
                self._rev = next_rev
                self._last_push_mono = sampled_at
                self._last_remaining_s = remaining_s
                self._last_error = None
                self._retry_after_mono = None
            else:
                self._retry_after_mono = time.monotonic() + self.enqueue_retry_backoff_s
