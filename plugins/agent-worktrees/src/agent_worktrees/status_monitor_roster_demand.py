"""Include managed mux projects in the existing scheduled computation owner."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import status_monitor_runtime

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

    Successful publication timestamps (``_published_at``) and attempt timestamps
    (``_attempted_at``) are tracked separately so a persistently failing project
    is neither marked current nor retried at 0.1 s intervals, and cannot drag
    healthy fresh projects into continuous sweeps.
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._published_at: dict[str, float] = {}
        self._full_published_at: dict[str, float] = {}
        self._attempted_at: dict[str, float] = {}
        self._observed_projects: set[str] = set()
        self._woke_early = False
        self._sweep_selected: set[str] | None = None
        self._sweep_interval: float = 0.0

    def reset(self) -> None:
        with self._lock:
            self._published_at.clear()
            self._full_published_at.clear()
            self._attempted_at.clear()
            self._observed_projects.clear()
            self._woke_early = False
            self._sweep_selected = None
            self._sweep_interval = 0.0

    def record_published(self, project: str, now: float | None = None, *, full: bool = True) -> None:
        ts = self._clock() if now is None else now
        with self._lock:
            self._published_at[project] = ts
            if full:
                self._full_published_at[project] = ts
                self._attempted_at[project] = ts

    def record_attempted(self, project: str, now: float | None = None) -> None:
        ts = self._clock() if now is None else now
        with self._lock:
            self._attempted_at[project] = ts

    def _last_touch_locked(self, project: str) -> float | None:
        pub = self._published_at.get(project)
        att = self._attempted_at.get(project)
        if pub is None:
            return att
        if att is None:
            return pub
        return max(pub, att)

    def _last_full_touch_locked(self, project: str) -> float | None:
        full = self._full_published_at.get(project)
        att = self._attempted_at.get(project)
        if full is None:
            return att
        if att is None:
            return full
        return max(full, att)

    def incremental_allowed(self, project: str, *, now: float | None = None) -> bool:
        """True when ``project`` has a fresh full publication and is not due for backstop."""
        ts = self._clock() if now is None else now
        with self._lock:
            interval = self._sweep_interval
            full_at = self._full_published_at.get(project)
            return full_at is not None and interval > 0 and (ts - full_at) < interval

    def should_publish(self, project: str, *, now: float | None = None) -> bool:
        ts = self._clock() if now is None else now
        with self._lock:
            self._observed_projects.add(project)
            selected = self._sweep_selected
            interval = self._sweep_interval
            if selected is None or project in selected:
                return True
            last = self._last_full_touch_locked(project)
            return last is None or (ts - last) >= interval

    def publish_active(self, publish_fn: Callable[[], int]) -> int:
        from . import config as cfg

        project = cfg.project_name()
        if not self.should_publish(project):
            return 0
        allow_inc = self.incremental_allowed(project)
        succeeded = False
        try:
            count = publish_fn()
            succeeded = True
            return count
        finally:
            if succeeded:
                self.record_published(project, full=not allow_inc)
            else:
                self.record_attempted(project)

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
            keep = external | changed | pending_refreshes | self._observed_projects
            for stale in [p for p in self._published_at if p not in keep]:
                self._published_at.pop(stale, None)
            for stale in [p for p in self._full_published_at if p not in keep]:
                self._full_published_at.pop(stale, None)
            for stale in [p for p in self._attempted_at if p not in keep]:
                self._attempted_at.pop(stale, None)
            # Repopulated during this sweep by active publish_active() checks so
            # projects that lose all mux sessions and external demand stop
            # constraining wait_seconds().
            self._observed_projects.clear()
            if woke_early and not (changed or pending_refreshes):
                selected = external | changed | pending_refreshes
            else:
                due = {
                    proj for proj in external
                    if (last := self._last_full_touch_locked(proj)) is None or (ts - last) >= interval
                }
                selected = changed | pending_refreshes | due
            self._sweep_selected = set(selected)
            self._sweep_interval = interval
            return selected

    def wait_seconds(
        self, external: set[str], *, interval: float, now: float | None = None,
    ) -> float:
        ts = self._clock() if now is None else now
        with self._lock:
            tracked = external | self._observed_projects
            if interval <= 0 or not tracked:
                return interval
            earliest_due: float | None = None
            for proj in tracked:
                last = self._last_full_touch_locked(proj)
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
        wait_fn: Callable[[Any, float], Any] | None = None,
    ) -> bool:
        if wait_fn is None:
            from .status_monitor_wake import _wake_interruptible_wait

            wait_fn = _wake_interruptible_wait
        woke = bool(wait_fn(wake_event, self.wait_seconds(external, interval=interval)))
        with self._lock:
            self._woke_early = woke
        return woke
