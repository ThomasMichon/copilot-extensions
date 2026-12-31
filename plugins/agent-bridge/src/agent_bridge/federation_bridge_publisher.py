"""Spoke-side publisher for negotiated local bridge_inventory snapshots."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from .federation_bridge_projection import (
    BridgeInventoryPublication,
    extract_source_ages,
    normalize_semantic_report,
)
from .federation_local_snapshot import local_bridge_inventory
from .federation_spoke_client import FederationSpokeClient

_DEFAULT_RENEW_INTERVAL_S = 15.0
_DEFAULT_FULL_REFRESH_INTERVAL_S = 60.0


def effective_renew_interval(report: dict[str, Any], default_s: float) -> float:
    """Renew observation leases before the shortest reported source budget expires."""
    min_budget: float | None = None
    sources = report.get("sources")
    if isinstance(sources, dict):
        for name, src in sources.items():
            if not isinstance(src, dict):
                continue
            budget = src.get("budget_s")
            if isinstance(budget, (int, float)) and not isinstance(budget, bool):
                val = float(budget)
                if val > 0:
                    min_budget = val if min_budget is None else min(min_budget, val)
            if name == "worktrees" and isinstance(children := src.get("sources"), dict):
                for child in children.values():
                    if isinstance(child, dict):
                        cb = child.get("budget_s")
                        if isinstance(cb, (int, float)) and not isinstance(cb, bool):
                            val = float(cb)
                            if val > 0:
                                min_budget = val if min_budget is None else min(min_budget, val)
    if min_budget is None:
        return default_s
    return min(default_s, max(0.5, min_budget * 0.5))


class BridgeInventoryPublisher:
    """Track semantic changes, budget-aware lease renewals, and failure invalidation."""

    def __init__(
        self,
        client: FederationSpokeClient,
        *,
        renew_interval_s: float = _DEFAULT_RENEW_INTERVAL_S,
        full_refresh_interval_s: float = _DEFAULT_FULL_REFRESH_INTERVAL_S,
    ) -> None:
        self._client = client
        self.enabled = False
        self.renew_interval_s = renew_interval_s
        self.full_refresh_interval_s = full_refresh_interval_s
        self._rev = 0
        self._prev_semantic: dict[str, Any] | None = None
        self._last_push_mono: float = 0.0
        self._last_full_push_mono: float = 0.0
        self._last_error: str | None = None

    def attach(self, *, enabled: bool) -> None:
        self.enabled = enabled
        self._prev_semantic = None
        self._last_push_mono = 0.0
        self._last_full_push_mono = 0.0
        self._last_error = None

    def reset_epoch(self) -> None:
        self._rev = 0
        self._prev_semantic = None
        self._last_push_mono = 0.0
        self._last_full_push_mono = 0.0
        self._last_error = None

    async def sync(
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
            if self._prev_semantic is not None or self._last_error != reason:
                next_rev = self._rev + 1
                pub = BridgeInventoryPublication(revision=next_rev, reason=reason)
                if self._client.enqueue_bridge_inventory(pub, action="remove"):
                    self._rev = next_rev
                    self._prev_semantic = None
                    self._last_error = reason
            return
        if generation != current_generation():
            return
        semantic = normalize_semantic_report(report)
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
                self._last_error = None
            return
        renew_interval = effective_renew_interval(report, self.renew_interval_s)
        if sampled_at - self._last_push_mono >= renew_interval:
            next_rev = self._rev + 1
            pub = BridgeInventoryPublication(
                revision=next_rev,
                lease_renew=True,
                sample_elapsed_s=elapsed_s,
                source_ages=extract_source_ages(report),
            )
            if self._client.enqueue_bridge_inventory(pub, action="upsert", sampled_at=sampled_at):
                self._rev = next_rev
                self._last_push_mono = sampled_at
                self._last_error = None
