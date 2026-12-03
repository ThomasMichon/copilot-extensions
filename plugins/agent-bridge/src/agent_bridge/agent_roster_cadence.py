"""Demand-aware sweep cadence for :class:`AgentRosterCache`.

Every namespace sweep spawns one ``namespace-list`` reader per namespace, so
the sweep cadence sets the daemon's idle process and disk-read rate. The
loop ticks at the active interval; a tick sweeps namespaces only when the
current sweep interval has elapsed -- the active interval while a reader has
asked within ``idle_after`` seconds or since the last sweep started, otherwise
the idle interval. A reader after an idle stretch is therefore picked up by the
next tick, even when the configured tick interval exceeds ``idle_after``.

Discovery freshness is deliberately separate from sweep freshness. The
published freshness deadline keeps its active-cadence derivation, so an idle
stretch never makes older rows report as complete: a reader arriving after
the deadline follows the existing stale-request join. Discovery is an
in-process manifest read that graceful-cutover readiness depends on, so it
is reconciled once its age reaches the deadline minus a reserve instead of
on every tick. The loop sleeps one active interval at most, and wakes
earlier when a sweep or that reconcile comes due, so sweep work already
elapsed shortens the wait rather than adding to it. A reconcile that comes
due during a sweep therefore runs as soon as the sweep ends, and the reserve
covers that sweep plus the discovery pass itself: the sweep's bounded scan
(the per-resolver ``list()`` timeout plus a 2-second margin, or the cycle
watchdog bound when that timeout is disabled) plus discovery's own bound,
the cycle watchdog timeout after which a pass is abandoned as hung. With
the defaults discovery runs about every 110 seconds; a deadline shorter
than the reserve reconciles discovery on every tick.
"""

from __future__ import annotations

import time

#: Seconds without a roster reader after which sweeps switch from the
#: active to the idle interval (``agent_roster_cache_idle_interval``).
DEFAULT_IDLE_AFTER = 300.0

#: Margin above the per-resolver ``list()`` timeout that a bounded scan is
#: allowed (the same margin the cycle watchdog's default bound adds).
_SCAN_MARGIN = 2.0


class _CadenceMixin:
    """Sweep and discovery scheduling for :class:`AgentRosterCache`."""

    _refresh_interval: float
    _freshness_deadline: float
    _watchdog_timeout: float
    _discovery_ok_at: float | None
    _discovery_ever_ok: bool

    def _init_cadence(self, idle_refresh_interval: float | None, idle_after: float) -> None:
        #: Sweep cadence once no reader has asked for ``idle_after``
        #: seconds, or ``None`` when idle backoff is disabled (a value not
        #: longer than the active cadence disables it).
        self._idle_refresh_interval = (
            idle_refresh_interval
            if idle_refresh_interval is not None
            and idle_refresh_interval > self._refresh_interval
            else None
        )
        self._idle_after = max(0.0, idle_after)
        self._last_demand_at: float | None = None
        self._last_sweep_at: float | None = None
        self._last_sweep_started_at: float | None = None
        #: A tick reconciles discovery once its age reaches this bound,
        #: leaving :meth:`_discovery_reserve` before the age could cross
        #: ``_freshness_deadline``.
        self._discovery_reconcile_age = max(
            0.0, self._freshness_deadline - self._discovery_reserve(),
        )
        self._force_discovery_next_cycle = True

    def _discovery_reserve(self) -> float:
        """Worst-case seconds from discovery coming due to its pass
        completing: a sweep already in progress (one bounded namespace
        scan), then a successful discovery pass, which may run until the
        watchdog timeout abandons it as hung."""
        from . import agent_registry as compat

        timeout = compat._namespace_list_resolver_timeout()
        sweep = timeout + _SCAN_MARGIN if timeout > 0 else self._watchdog_timeout
        return min(sweep, self._watchdog_timeout) + self._watchdog_timeout

    def note_demand(self) -> None:
        """Record that a reader asked for the roster (thread-safe: a single
        float store the loop reads at its next tick)."""
        self._last_demand_at = time.monotonic()

    def _sweep_interval(self, now: float) -> float:
        """Active cadence while a reader asked within ``idle_after``
        seconds or after the last sweep started (demand no sweep has
        serviced yet), otherwise the idle cadence (if enabled)."""
        idle = self._idle_refresh_interval
        last = self._last_demand_at
        if idle is None or (last is not None and (
            now - last < self._idle_after or self._demand_unserviced(last)
        )):
            return self._refresh_interval
        return idle

    def _demand_unserviced(self, demand_at: float) -> bool:
        started = self._last_sweep_started_at
        return started is None or demand_at >= started

    def _sweep_due(self, now: float) -> bool:
        last = self._last_sweep_at
        # Ticks are one active interval apart; the tolerance keeps scheduler
        # jitter from pushing a due sweep to the following tick.
        return last is None or now - last >= self._sweep_interval(now) - 1.0

    def _discovery_due_at(self) -> float | None:
        """When the last clean discovery pass reaches the reconcile age, or
        ``None`` while discovery must run on every tick (the first tick, or
        no clean pass yet)."""
        ok_at = self._discovery_ok_at
        if self._force_discovery_next_cycle or not self._discovery_ever_ok or ok_at is None:
            return None
        return ok_at + self._discovery_reconcile_age

    def _take_discovery_force(self, now: float) -> bool:
        """Whether this tick must run discovery: always on the first tick,
        then only once the last clean pass reaches the reconcile age."""
        if self._force_discovery_next_cycle:
            self._force_discovery_next_cycle = False
            return True
        due = self._discovery_due_at()
        return due is None or now >= due

    def _next_tick_delay(self, now: float, *, discovery_ran: bool) -> float:
        """Seconds until the next tick: one active interval at most, less
        when a sweep or the discovery reconcile comes due first, so elapsed
        sweep work counts against the wait. A reconcile already overdue
        after this tick's own discovery pass (a deadline shorter than the
        reserve) waits for the next regular tick instead of spinning."""
        delay = self._refresh_interval
        last = self._last_sweep_at
        if last is not None:
            delay = min(delay, last + self._sweep_interval(now) - now)
        due = self._discovery_due_at()
        if due is not None and not (discovery_ran and due <= now):
            delay = min(delay, due - now)
        return max(0.0, delay)
