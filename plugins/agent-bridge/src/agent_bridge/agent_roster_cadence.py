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
in-process manifest read that graceful-cutover readiness depends on, so a
tick reconciles it before its age could cross the deadline instead of
forcing it on every tick. Ticks are one active interval apart *plus* the
previous tick's work, so the reconcile bound keeps half an interval of
allowance for sweep duration and scheduler jitter: with the defaults
discovery runs on every other tick while a sweep stays under 30 seconds, and
on every tick once sweeps take longer.
"""

from __future__ import annotations

import time

#: Seconds without a roster reader after which sweeps switch from the
#: active to the idle interval (``agent_roster_cache_idle_interval``).
DEFAULT_IDLE_AFTER = 300.0


class _CadenceMixin:
    """Sweep and discovery scheduling for :class:`AgentRosterCache`."""

    _refresh_interval: float
    _freshness_deadline: float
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
        #: A tick reconciles discovery once its age passes this bound,
        #: leaving one tick interval plus half an interval (the previous
        #: tick's sweep and discovery duration, and scheduler jitter)
        #: before the age could cross ``_freshness_deadline``.
        self._discovery_reconcile_age = max(
            0.0, self._freshness_deadline - 1.5 * self._refresh_interval,
        )
        self._force_discovery_next_cycle = True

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

    def _take_discovery_force(self, now: float) -> bool:
        """Whether this tick must run discovery: always on the first tick,
        then only once the last clean pass is older than the reconcile age."""
        if self._force_discovery_next_cycle:
            self._force_discovery_next_cycle = False
            return True
        ok_at = self._discovery_ok_at
        return (
            not self._discovery_ever_ok
            or ok_at is None
            or now - ok_at > self._discovery_reconcile_age
        )
