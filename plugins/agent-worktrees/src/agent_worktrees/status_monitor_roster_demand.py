"""Include managed mux projects in the existing scheduled computation owner."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Collection, Mapping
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


_DEFAULT_MIN_CHANGE_INTERVAL = 5.0


class RosterPublishCadence:
    """Scope early-wake roster sweeps to changed, pending-refresh, or due projects.

    Successful publication timestamps (``_published_at``) and attempt timestamps
    (``_attempted_at``) are tracked separately so a persistently failing project
    is neither marked current nor retried at 0.1 s intervals, and cannot drag
    healthy fresh projects into continuous sweeps.

    Non-roster early wakes (status-bar segment invalidations, observation wakes,
    allocation ticks) never fan out full publications to fresh projects; only
    changed, pending-refresh, newly demanded, or backstop-overdue projects run.

    Change-triggered sweeps are throttled per project by ``min_change_interval``
    (capped to ``interval``) so concurrent updates noted during a sweep coalesce
    into one follow-up sweep instead of spinning back-to-back.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        min_change_interval: float = _DEFAULT_MIN_CHANGE_INTERVAL,
        background_interval: float | None = None,
        full_backstop_interval: float | None = None,
    ) -> None:
        self._clock = clock
        self._min_change_interval = max(0.0, float(min_change_interval))
        self._background_interval = (
            None if background_interval is None else max(0.0, float(background_interval))
        )
        self._full_backstop_interval = (
            None if full_backstop_interval is None else max(0.0, float(full_backstop_interval))
        )
        self._lock = threading.Lock()
        self._published_at: dict[str, float] = {}
        self._active_published_at: dict[str, float] = {}
        self._background_published_at: dict[str, float] = {}
        self._full_published_at: dict[str, float] = {}
        self._attempted_at: dict[str, float] = {}
        self._observed_projects: set[str] = set()
        self._deferred_changed: set[str] = set()
        self._refresh_attempted: set[str] = set()
        self._refresh_attempted_ids: dict[str, set[str]] = {}
        self._sweep_selected: set[str] | None = None
        self._sweep_due_active: set[str] = set()
        self._sweep_interval: float = 0.0

    @property
    def _tiered(self) -> bool:
        return self._background_interval is not None or self._full_backstop_interval is not None

    def _effective_full_interval(self, interval: float) -> float:
        if self._full_backstop_interval is None:
            return interval
        return max(interval, self._full_backstop_interval)

    def _effective_background_interval(self, interval: float) -> float | None:
        if self._background_interval is None:
            return None
        return max(interval, self._background_interval)

    def reset(self) -> None:
        with self._lock:
            self._published_at.clear()
            self._active_published_at.clear()
            self._background_published_at.clear()
            self._full_published_at.clear()
            self._attempted_at.clear()
            self._observed_projects.clear()
            self._deferred_changed.clear()
            self._refresh_attempted.clear()
            self._refresh_attempted_ids.clear()
            self._sweep_selected = None
            self._sweep_due_active.clear()
            self._sweep_interval = 0.0

    def deferred_projects(self) -> frozenset[str]:
        """Projects currently held behind ``min_change_interval`` coalescing."""
        with self._lock:
            return frozenset(self._deferred_changed)

    def _change_throttle(self, interval: float) -> float:
        if interval <= 0 or self._min_change_interval <= 0:
            return 0.0
        return min(self._min_change_interval, interval)

    def record_published(
        self,
        project: str,
        now: float | None = None,
        *,
        full: bool = True,
        mode: str | None = None,
    ) -> None:
        ts = self._clock() if now is None else now
        with self._lock:
            self._published_at[project] = ts
            if full:
                self._active_published_at[project] = ts
                self._background_published_at[project] = ts
                self._full_published_at[project] = ts
                self._attempted_at[project] = ts
            elif mode == "background":
                self._active_published_at[project] = ts
                self._background_published_at[project] = ts
                self._attempted_at[project] = ts
            elif mode == "active":
                self._active_published_at[project] = ts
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

    def _last_active_touch_locked(self, project: str) -> float | None:
        if not self._tiered:
            return self._last_full_touch_locked(project)
        active = self._active_published_at.get(project)
        att = self._attempted_at.get(project)
        if active is None:
            return att
        if att is None:
            return active
        return max(active, att)

    def _sweep_mode_locked(self, project: str, ts: float) -> str:
        interval = self._sweep_interval
        full_interval = self._effective_full_interval(interval)
        full_at = self._full_published_at.get(project)
        if full_at is None or interval <= 0 or (ts - full_at) >= full_interval:
            return "full"
        if not self._tiered:
            return "targeted"
        bg_interval = self._effective_background_interval(interval)
        if bg_interval is not None:
            bg_at = self._background_published_at.get(project)
            if bg_at is None or (ts - bg_at) >= bg_interval:
                return "background"
        active_at = self._active_published_at.get(project)
        if project in self._sweep_due_active or active_at is None or (ts - active_at) >= interval:
            return "active"
        return "targeted"

    def sweep_mode(self, project: str, *, now: float | None = None) -> str:
        """Return ``'full'``, ``'background'``, ``'active'``, or ``'targeted'`` for ``project``."""
        ts = self._clock() if now is None else now
        with self._lock:
            return self._sweep_mode_locked(project, ts)

    def incremental_allowed(self, project: str, *, now: float | None = None) -> bool:
        """True when ``project`` has a fresh full publication and is not due for full backstop."""
        ts = self._clock() if now is None else now
        with self._lock:
            interval = self._sweep_interval
            full_interval = self._effective_full_interval(interval)
            full_at = self._full_published_at.get(project)
            return full_at is not None and interval > 0 and (ts - full_at) < full_interval

    def should_publish(self, project: str, *, now: float | None = None) -> bool:
        ts = self._clock() if now is None else now
        with self._lock:
            self._observed_projects.add(project)
            selected = self._sweep_selected
            interval = self._sweep_interval
            if selected is None or project in selected:
                return True
            last = self._last_active_touch_locked(project)
            return last is None or (ts - last) >= interval

    def publish_active(
        self,
        publish_fn: Callable[[], int],
        *,
        was_incremental: Callable[[str], bool] | None = None,
    ) -> int:
        from . import config as cfg

        project = cfg.project_name()
        if not self.should_publish(project):
            return 0
        planned_mode = self.sweep_mode(project)
        allow_inc = planned_mode != "full"
        succeeded = False
        try:
            count = publish_fn()
            succeeded = True
            return count
        finally:
            if succeeded:
                ran_incremental = (
                    allow_inc
                    if was_incremental is None
                    else (allow_inc and bool(was_incremental(project)))
                )
                self.record_published(
                    project, full=not ran_incremental,
                    mode=planned_mode if ran_incremental else "full",
                )
            else:
                self.record_attempted(project)

    def select_projects(
        self,
        external: set[str],
        changed: set[str],
        pending_refreshes: set[str] | Mapping[str, Collection[str]],
        *,
        interval: float,
        now: float | None = None,
    ) -> set[str]:
        ts = self._clock() if now is None else now
        throttle = self._change_throttle(interval)
        pending_by_id: dict[str, set[str]] | None
        if isinstance(pending_refreshes, Mapping):
            mapped = {
                proj: set(ids) for proj, ids in pending_refreshes.items() if ids
            }
            pending_by_id = mapped
            pending_projects = set(mapped)
        else:
            pending_by_id = None
            pending_projects = set(pending_refreshes)
        with self._lock:
            all_changed = set(changed) | self._deferred_changed
            keep = external | all_changed | pending_projects | self._observed_projects
            for stale in [p for p in self._published_at if p not in keep]:
                self._published_at.pop(stale, None)
            for stale in [p for p in self._active_published_at if p not in keep]:
                self._active_published_at.pop(stale, None)
            for stale in [p for p in self._background_published_at if p not in keep]:
                self._background_published_at.pop(stale, None)
            for stale in [p for p in self._full_published_at if p not in keep]:
                self._full_published_at.pop(stale, None)
            for stale in [p for p in self._attempted_at if p not in keep]:
                self._attempted_at.pop(stale, None)
            # Repopulated during this sweep by active publish_active() checks so
            # projects that lose all mux sessions and external demand stop
            # constraining wait_seconds().
            self._observed_projects.clear()

            # Allow the first sweep for each newly pending point-refresh promptly,
            # but throttle subsequent retries of the same pending request(s)
            # (e.g., after mid-sweep changes defer receipt completion) so continuous
            # changes cannot spin back-to-back full-roster sweeps.
            fresh_refreshes: set[str] = set()
            retry_refreshes: set[str] = set()
            if pending_by_id is not None:
                self._refresh_attempted.clear()
                next_attempted: dict[str, set[str]] = {}
                for proj, current_ids in pending_by_id.items():
                    seen_ids = self._refresh_attempted_ids.get(proj, set()) & current_ids
                    if current_ids - seen_ids:
                        fresh_refreshes.add(proj)
                        next_attempted[proj] = set(current_ids)
                    else:
                        retry_refreshes.add(proj)
                        next_attempted[proj] = seen_ids
                self._refresh_attempted_ids = next_attempted
            else:
                self._refresh_attempted_ids.clear()
                self._refresh_attempted &= pending_projects
                fresh_refreshes = pending_projects - self._refresh_attempted
                retry_refreshes = pending_projects & self._refresh_attempted
                self._refresh_attempted.update(fresh_refreshes)

            ready_throttled: set[str] = set()
            still_deferred: set[str] = set()
            for proj in all_changed | retry_refreshes:
                last = self._last_touch_locked(proj)
                if last is None or throttle <= 0.0 or (ts - last) >= throttle:
                    ready_throttled.add(proj)
                else:
                    still_deferred.add(proj)
            self._deferred_changed = still_deferred - fresh_refreshes

            due = {
                proj for proj in external
                if (last := self._last_active_touch_locked(proj)) is None or (ts - last) >= interval
            }
            selected = ready_throttled | fresh_refreshes | due
            self._sweep_selected = set(selected)
            self._sweep_due_active = set(due)
            self._sweep_interval = interval
            return selected

    def wait_seconds(
        self, external: set[str], *, interval: float, now: float | None = None,
    ) -> float:
        ts = self._clock() if now is None else now
        throttle = self._change_throttle(interval)
        with self._lock:
            tracked = external | self._observed_projects | self._deferred_changed
            if interval <= 0 or not tracked:
                return interval
            earliest_due: float | None = None
            for proj in tracked:
                if proj in self._deferred_changed:
                    last = self._last_touch_locked(proj)
                    due_at = ts if last is None else last + throttle
                else:
                    last = self._last_active_touch_locked(proj)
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
        return bool(wait_fn(wake_event, self.wait_seconds(external, interval=interval)))
