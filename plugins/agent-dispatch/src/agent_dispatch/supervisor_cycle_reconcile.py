"""Ordered registration reconciliation for the singleton supervisor."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from concurrent.futures import Future
from typing import TYPE_CHECKING, Any, cast

from .companion import CompanionError, CompanionIndeterminate, CompanionProcess
from .registrations import RegistrationKind
from .supervisor_registration import _spec_fingerprint

if TYPE_CHECKING:
    from .companion import CompanionController, CompanionResolution
    from .supervisor_registration import ManagedUnit, ReconcileSummary

log = logging.getLogger("agent-dispatch.supervisor-daemon")


class SupervisorCycleReconciliation:
    """Mixin that reconciles registrations in their required lifecycle order."""

    if TYPE_CHECKING:
        clock: Callable[[], float]
        max_restarts: int | None
        restart_backoff: float
        _units: dict[str, ManagedUnit]
        _deduplicated: list[str]
        _conflicts: list[str]
        _managed_uncertain: set[str]
        _unmanaged_health_futures: dict[str, Future[bool | None]]

        def _desired(self) -> dict[str, dict[str, Any]]: ...
        def _phase(self, phase: str) -> None: ...
        def _stop(self, rid: str) -> bool: ...
        def _withdraw_stopped_managed(self, desired: dict[str, dict[str, Any]]) -> None: ...
        def _reconcile_transition_groups(
            self, desired: dict[str, dict[str, Any]], summary: ReconcileSummary, *,
            deadline: float,
        ) -> set[str]: ...
        def _reconcile_managed(
            self, desired: dict[str, dict[str, Any]], summary: ReconcileSummary, *,
            skip: set[str] | None = None, deadline: float | None = None,
        ) -> set[str]: ...
        def _cleanup_managed_runtimes(self) -> None: ...
        def _companion(self) -> CompanionController: ...
        def _poll_unmanaged_health(
            self, rid: str, resolution: CompanionResolution, deadline: float,
        ) -> bool | None: ...
        def _start(
            self, reg: dict[str, Any], summary: ReconcileSummary, *, bucket: str,
        ) -> None: ...
        def progress_snapshot(self) -> dict[str, Any]: ...

    def _note_unit_healthy(self, unit: ManagedUnit, now: float) -> None:
        if (now - unit.started_at) >= 60.0 and (unit.rapid_crashes or unit.restart_after):
            unit.rapid_crashes = 0
            unit.restart_after = 0.0

    def _note_unit_crashed(self, unit: ManagedUnit, now: float) -> float:
        if unit.crashed_at is None:
            unit.crashed_at = now
        uptime = unit.crashed_at - unit.started_at
        if uptime >= 60.0:
            unit.rapid_crashes = 0
            unit.restart_after = 0.0
        return uptime

    def _apply_crash_backoff(
        self, previous: ManagedUnit, revived: ManagedUnit, now: float,
    ) -> None:
        uptime = (
            previous.crashed_at if previous.crashed_at is not None else now
        ) - previous.started_at
        rapid = 1 if uptime >= 60.0 else previous.rapid_crashes + 1
        max_backoff = max(self.restart_backoff, 300.0)
        if rapid <= 1 or self.restart_backoff <= 0:
            delay = self.restart_backoff
        else:
            delay = self.restart_backoff
            for _ in range(rapid - 1):
                if delay >= max_backoff:
                    break
                delay *= 2.0
            delay = min(delay, max_backoff)
        revived.rapid_crashes = rapid
        revived.restart_after = now + delay

    def _reconcile_cycle(
        self, summary: ReconcileSummary, reconcile_deadline: float,
    ) -> ReconcileSummary:
        self._phase("discovery")
        desired = self._desired()
        self._phase("units")
        summary.deduplicated = list(self._deduplicated)
        summary.conflicts = list(self._conflicts)
        # 1. stop units no longer desired (removed or paused)
        for rid in list(self._units):
            if rid not in desired:
                stopped_unit = self._units[rid]
                if self._stop(rid):
                    summary.stopped.append(rid)
                    if (
                        stopped_unit.companion_resolution is not None
                        and stopped_unit.registration.get("spec", {}).get("managed_runtime")
                        and rid not in self._managed_uncertain
                    ):
                        self._withdraw_stopped_managed(desired)

        # 2. restart units whose definition changed
        grouped = self._reconcile_transition_groups(desired, summary, deadline=reconcile_deadline)
        self._phase("managed")
        managed = self._reconcile_managed(desired, summary, skip=grouped, deadline=reconcile_deadline)
        self._cleanup_managed_runtimes()
        for rid, reg in desired.items():
            if rid in managed or rid in grouped:
                continue
            unit = self._units.get(rid)
            if unit is not None and _spec_fingerprint(reg) != unit.fingerprint:
                if self._stop(rid):
                    if unit.registration.get("spec", {}).get("managed_runtime"):
                        self._companion().forget_managed(rid)
                    self._start(reg, summary, bucket="restarted")

        # 3. revive crashed units (backoff-gated, cap-bounded)
        now = self.clock()
        # Health shares the discovery/receipt/managed phase deadline.
        health_deadline = reconcile_deadline
        self._phase("health")
        for rid, reg in desired.items():
            if rid in managed or rid in grouped:
                continue
            unit = self._units.get(rid)
            if unit is None or unit.proc is None:
                continue
            if (
                unit.kind == RegistrationKind.PLUGIN_COMPANION
                and unit.proc.poll() is None
            ):
                resolution = unit.companion_resolution
                if resolution is None:
                    log.error("companion %s has no owner for its health check", rid)
                    summary.skipped.append(rid)
                    continue
                healthy = self._poll_unmanaged_health(
                    rid, resolution, health_deadline
                )
                if healthy is False:
                    summary.unhealthy.append(rid)
                    self._stop(rid)
                    self._start(reg, summary, bucket="restarted")
                    continue
                if healthy is None:
                    # Probe just submitted or still in flight -- never block;
                    # treat as healthy for THIS tick and re-check next time --
                    # UNLESS the process has already exited in the meantime,
                    # since a probe that will never resolve for an already-
                    # exited process (e.g. a socket-based check that just
                    # hangs) must not permanently suppress crash-revival by
                    # deferring forever. Fall through to the existing crash
                    # handling below in that case.
                    if unit.proc.poll() is None:
                        continue
            if unit.proc.poll() is None:
                self._note_unit_healthy(unit, now)
                continue  # still running
            # crashed -- capture first-observed exit time before retirement so
            # retry delays on companion teardown never look like healthy uptime.
            self._note_unit_crashed(unit, now)
            if unit.kind != RegistrationKind.PLUGIN_COMPANION:
                from .supervisor_registration import settle_exited_registration_instance

                settle_exited_registration_instance(unit.proc)
            if unit.kind == RegistrationKind.PLUGIN_COMPANION:
                resolution = unit.companion_resolution
                if resolution is None:
                    log.error("companion %s has no owner for crash retirement", rid)
                    summary.skipped.append(rid)
                    continue
                try:
                    self._companion().retire_crashed(
                        resolution, cast(CompanionProcess, unit.proc)
                    )
                except (
                    CompanionError,
                    CompanionIndeterminate,
                    OSError,
                    subprocess.SubprocessError,
                ) as exc:
                    log.error(
                        "could not retire crashed companion %s tree: %s",
                        rid,
                        exc,
                    )
                    summary.skipped.append(rid)
                    continue
            if self.max_restarts is not None and unit.restarts >= self.max_restarts:
                log.error(
                    "registration %s exceeded max restarts (%d); leaving stopped",
                    rid, self.max_restarts,
                )
                unit.dead = True
                unit.proc = None
                summary.skipped.append(rid)
                continue
            if unit.restart_after and now < unit.restart_after:
                continue  # still in backoff
            unit.restarts += 1
            self._units.pop(rid, None)
            # Any in-flight health probe belonged to the crashed process;
            # never let it linger and have its (stale) result silently
            # applied to the freshly-revived one on a later tick -- it stays
            # tracked in _probe_inflight for shutdown() regardless.
            self._unmanaged_health_futures.pop(rid, None)
            self._start(reg, summary, bucket="revived")
            revived = self._units.get(rid)
            if revived is not None:
                revived.restarts = unit.restarts
                self._apply_crash_backoff(unit, revived, now)

        # 4. start newly-registered units
        for rid, reg in desired.items():
            if rid in managed or rid in grouped:
                continue
            if rid not in self._units:
                self._start(reg, summary, bucket="started")

        def _alive(unit: ManagedUnit) -> bool:
            return unit.proc is not None and unit.proc.poll() is None

        summary.running = sorted(
            rid for rid, unit in self._units.items() if not unit.dead and _alive(unit)
        )
        summary.backing_off = sorted(
            rid for rid, unit in self._units.items() if not unit.dead and not _alive(unit)
        )
        summary.dead = sorted(rid for rid, unit in self._units.items() if unit.dead)
        self._phase("complete")
        summary.progress = self.progress_snapshot()
        return summary
