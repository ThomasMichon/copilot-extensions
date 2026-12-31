"""Parallel unit-teardown helpers for SupervisorDaemon."""

from __future__ import annotations

import contextlib
import logging
import subprocess
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Protocol, cast

from .companion import (
    CompanionController,
    CompanionError,
    CompanionIndeterminate,
    CompanionProcess,
)
from .registrations import RegistrationKind
from .supervisor_registration import (
    ManagedUnit,
    ProcHandle,
    settle_exited_registration_instance,
)

UNIT_STOP_TIMEOUT_SECONDS = 10.0
MAX_PARALLEL_COMPANION_STOPS = 8


class ShutdownTarget(Protocol):
    """Minimal SupervisorDaemon surface used by unit-teardown helpers."""

    _units: dict[str, ManagedUnit]
    _source_handoff: dict[str, Any] | None
    _unmanaged_health_futures: dict[str, Future[bool | None]]
    _managed_health_futures: dict[str, tuple[str, Future[bool | None]]]
    _managed_validate_futures: dict[str, tuple[str, Future[None]]]
    _managed_recovery_validate_futures: dict[str, tuple[str, Future[None]]]

    def _companion(self) -> CompanionController: ...


def _is_source_withdrawing(daemon: ShutdownTarget) -> bool:
    handoff = daemon._source_handoff
    return handoff is not None and handoff.get("phase") == "withdrawing"


def retire_companion_unit(
    companion: CompanionController,
    rid: str,
    unit: ManagedUnit,
    proc: ProcHandle,
    *,
    source_withdrawing: bool,
    log: logging.Logger,
) -> bool:
    """Stop one PLUGIN_COMPANION unit; returns False when retirement is unconfirmed."""
    resolution = unit.companion_resolution
    if resolution is None:
        log.error("cannot confirm retirement of companion %s without its resolution", rid)
        return False
    companion_process = cast(CompanionProcess, proc)
    try:
        companion.stop(resolution, companion_process)
    except (CompanionError, CompanionIndeterminate, OSError, subprocess.SubprocessError):
        if source_withdrawing:
            return False
        if resolution.managed_snapshot is not None:
            log.exception("cannot confirm retirement of managed companion %s", rid)
            return False
        log.exception("error stopping companion %s; forcing retirement", rid)
        with contextlib.suppress(
            CompanionError,
            CompanionIndeterminate,
            OSError,
            subprocess.SubprocessError,
        ):
            companion.retire_crashed(resolution, companion_process)
    return True


def finalize_stopped_unit(
    daemon: ShutdownTarget,
    rid: str,
    proc: ProcHandle | None,
    *,
    source_withdrawing: bool,
) -> bool:
    """Settle an exited unit and clear its daemon-owned tracking entries."""
    if source_withdrawing and proc is not None and proc.poll() is None:
        return False
    if proc is not None and proc.poll() is not None:
        settle_exited_registration_instance(proc)
    daemon._units.pop(rid, None)
    daemon._unmanaged_health_futures.pop(rid, None)
    daemon._managed_health_futures.pop(rid, None)
    daemon._managed_validate_futures.pop(rid, None)
    daemon._managed_recovery_validate_futures.pop(rid, None)
    return True


def stop_unit(
    daemon: ShutdownTarget,
    rid: str,
    *,
    log: logging.Logger,
    timeout: float = UNIT_STOP_TIMEOUT_SECONDS,
) -> bool:
    """Stop a single managed unit, preserving source_withdrawing fail-closed rules."""
    unit = daemon._units.get(rid)
    if unit is None:
        return False
    proc = unit.proc
    source_withdrawing = _is_source_withdrawing(daemon)
    if proc is not None and unit.kind == RegistrationKind.PLUGIN_COMPANION:
        if not retire_companion_unit(
            daemon._companion(),
            rid,
            unit,
            proc,
            source_withdrawing=source_withdrawing,
            log=log,
        ):
            return False
    elif proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=timeout)
        except Exception:  # pragma: no cover -- best-effort teardown
            log.exception("error stopping registration %s", rid)
            if source_withdrawing:
                return False
    return finalize_stopped_unit(daemon, rid, proc, source_withdrawing=source_withdrawing)


def stop_all_units(
    daemon: ShutdownTarget,
    *,
    log: logging.Logger,
    timeout: float = UNIT_STOP_TIMEOUT_SECONDS,
    max_companion_workers: int = MAX_PARALLEL_COMPANION_STOPS,
) -> None:
    """Wind down all tracked units in parallel while keeping dict mutations on caller thread."""
    rids = list(daemon._units)
    if not rids:
        return
    if len(rids) == 1:
        stop_unit(daemon, rids[0], log=log, timeout=timeout)
        return
    source_withdrawing = _is_source_withdrawing(daemon)
    companions: list[tuple[str, ManagedUnit, ProcHandle]] = []
    others: list[tuple[str, ProcHandle | None]] = []
    for rid in rids:
        unit = daemon._units.get(rid)
        if unit is None:
            continue
        proc = unit.proc
        if proc is not None and unit.kind == RegistrationKind.PLUGIN_COMPANION:
            companions.append((rid, unit, proc))
        else:
            others.append((rid, proc))

    failed: set[str] = set()
    signaled: list[tuple[str, ProcHandle]] = []
    for rid, proc in others:
        if proc is None or proc.poll() is not None:
            continue
        try:
            proc.terminate()
            signaled.append((rid, proc))
        except Exception:  # pragma: no cover -- best-effort teardown
            log.exception("error stopping registration %s", rid)
            if source_withdrawing:
                failed.add(rid)
    other_deadline = time.monotonic() + timeout

    if companions:
        companion = daemon._companion()
        if len(companions) == 1:
            rid, unit, proc = companions[0]
            if not retire_companion_unit(
                companion,
                rid,
                unit,
                proc,
                source_withdrawing=source_withdrawing,
                log=log,
            ):
                failed.add(rid)
        else:
            workers = min(len(companions), max_companion_workers)
            with ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="dispatch-stop",
            ) as pool:
                futures = {
                    rid: pool.submit(
                        retire_companion_unit,
                        companion,
                        rid,
                        unit,
                        proc,
                        source_withdrawing=source_withdrawing,
                        log=log,
                    )
                    for rid, unit, proc in companions
                }
                for rid, future in futures.items():
                    try:
                        ok = future.result()
                    except Exception:  # pragma: no cover -- best-effort teardown
                        log.exception("error stopping companion %s", rid)
                        ok = False
                    if not ok:
                        failed.add(rid)

    for rid, proc in signaled:
        if proc.poll() is not None:
            continue
        try:
            proc.wait(timeout=max(0.0, other_deadline - time.monotonic()))
        except Exception:  # pragma: no cover -- best-effort teardown
            log.exception("error stopping registration %s", rid)
            if source_withdrawing:
                failed.add(rid)

    for rid, _unit, proc in companions:
        if rid not in failed:
            finalize_stopped_unit(daemon, rid, proc, source_withdrawing=source_withdrawing)
    for rid, proc in others:
        if rid not in failed:
            finalize_stopped_unit(daemon, rid, proc, source_withdrawing=source_withdrawing)
