"""Include managed mux projects in the existing scheduled computation owner."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import config as cfg, status_monitor_runtime
from .status_monitor_wake import _wake_interruptible_wait

if TYPE_CHECKING:
    from .mux_link import ManagedMuxCache


def managed_roster_projects(cache: ManagedMuxCache | None) -> set[str]:
    entries, _, _ = status_monitor_runtime._monitor_managed_session_union(cache, {})
    return {
        entry["project"] for entry in entries.values()
        if isinstance(entry.get("project"), str) and entry["project"]
    }


def scheduled_roster_projects(
    picker_projects: set[str], list_projects: set[str], runtime_projects: set[str],
    cache: ManagedMuxCache | None,
) -> set[str]:
    """Combine the existing demand sources with fresh managed mux enrollment."""
    return picker_projects | list_projects | runtime_projects | managed_roster_projects(cache)


class RosterPublishCadence:
    """Scope early-wake roster sweeps to changed, pending-refresh, or due projects.

    A periodic backstop tick (``woke_early=False``) still publishes every
    demanded project. An early wake (``woke_early=True``) publishes projects
    with queued change events, pending point-refreshes, no prior publication,
    or elapsed time >= ``interval``, skipping unrelated fresh projects until
    their own backstop expires.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._published_at: dict[str, float] = {}
        self._woke_early = False

    def reset(self) -> None:
        with self._lock:
            self._published_at.clear()
            self._woke_early = False

    def record_published(self, project: str, now: float | None = None) -> None:
        ts = self._clock() if now is None else now
        with self._lock:
            self._published_at[project] = ts

    def publish_active(self, publish_fn: Callable[[], int]) -> int:
        count = publish_fn()
        self.record_published(cfg.project_name())
        return count

    def select_projects(
        self,
        external: set[str],
        changed: set[str],
        pending_refreshes: set[str],
        *,
        interval: float,
        now: float | None = None,
    ) -> set[str]:
        ts = self._clock() if now is None else now
        with self._lock:
            woke_early = self._woke_early
            published = dict(self._published_at)
            # Prune projects no longer demanded and not just changed.
            keep = external | changed | pending_refreshes
            for stale in [p for p in self._published_at if p not in keep]:
                self._published_at.pop(stale, None)
        if not woke_early or not (changed or pending_refreshes):
            return external | changed | pending_refreshes
        due = {
            proj for proj in external
            if proj not in published or (ts - published[proj]) >= interval
        }
        return changed | pending_refreshes | due

    def wait_seconds(
        self, external: set[str], *, interval: float, now: float | None = None,
    ) -> float:
        if interval <= 0 or not external:
            return interval
        ts = self._clock() if now is None else now
        with self._lock:
            earliest_due: float | None = None
            for proj in external:
                last = self._published_at.get(proj)
                due_at = ts if last is None else last + interval
                if earliest_due is None or due_at < earliest_due:
                    earliest_due = due_at
        if earliest_due is None:
            return interval
        remaining = earliest_due - ts
        if remaining >= interval:
            return interval
        return max(0.1, remaining)

    def wait(
        self,
        wake_event: Any,
        external: set[str],
        *,
        interval: float,
        wait_fn: Callable[[Any, float], Any] = _wake_interruptible_wait,
    ) -> bool:
        woke = bool(wait_fn(wake_event, self.wait_seconds(external, interval=interval)))
        with self._lock:
            self._woke_early = woke
        return woke
