"""Bind Source coordinator reconciliation to a stable, observed route."""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path
from typing import Any

from zdd import routing

from . import config
from .windows_coordinator_owner import CoordinatorTokenContextError, require_routed_owner

_DEFAULT_CUTOVER_LOCK_WAIT_S = 30.0
_WINDOWS_RECONCILE_LOCK_WAIT_S = 120.0
_MAX_CUTOVER_LOCK_WAIT_S = 180.0


class ExplicitHealthTimeoutAction(argparse.Action):
    """Preserve the 60s ``--health-timeout`` default while recording explicit flags."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        setattr(namespace, "_health_timeout_explicit", True)


def _positive_finite(value: object, fallback: float) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        numeric = float(value)
        if math.isfinite(numeric) and numeric > 0:
            return numeric
    return fallback


def cutover_lock_wait_budget(
    args: object, *, source_replacement: bool, reconcile_existing: bool,
) -> float:
    """Derive the ``serve-start.lock`` wait budget from caller cutover timeouts.

    - ``reconcile_existing`` callers pass their overall timeout in
      ``args.health_timeout`` and must never block past it (capped at 120s on
      Windows and 30s on POSIX).
    - ``source_replacement`` (installer ``__source-start``) allows a concurrent
      cold-venv cutover up to ``min(180s, health_timeout + drain_timeout)``
      (120s for ``__source-start``'s 60s health + 60s drain, inside its 360s
      start callback budget).
    - Ordinary ``deploy`` retains its 30s floor while honoring larger explicit
      ``--health-timeout`` values up to 180s.
    """
    health_timeout = _positive_finite(
        getattr(args, "health_timeout", _DEFAULT_CUTOVER_LOCK_WAIT_S),
        _DEFAULT_CUTOVER_LOCK_WAIT_S,
    )
    if reconcile_existing:
        cap = (
            _WINDOWS_RECONCILE_LOCK_WAIT_S
            if sys.platform == "win32"
            else _DEFAULT_CUTOVER_LOCK_WAIT_S
        )
        return min(cap, health_timeout)
    if source_replacement:
        drain_timeout = _positive_finite(getattr(args, "drain_timeout", 0.0), 0.0)
        return min(_MAX_CUTOVER_LOCK_WAIT_S, health_timeout + drain_timeout)
    if not getattr(args, "_health_timeout_explicit", False):
        return _DEFAULT_CUTOVER_LOCK_WAIT_S
    return min(_MAX_CUTOVER_LOCK_WAIT_S, max(_DEFAULT_CUTOVER_LOCK_WAIT_S, health_timeout))


def acquire_cutover_lock(
    routing_dir: Path,
    args: object,
    *,
    source_replacement: bool,
    reconcile_existing: bool,
    clock: Any,
) -> Any | None:
    """Acquire ``serve-start.lock`` within the caller's cutover wait budget."""
    from .single_instance import SingleInstance, read_holder_pid

    routing_lock_path = config.coordinator_start_lock_path(routing_dir)
    routing_lock = SingleInstance(routing_lock_path)
    acquired = routing_lock.acquire()
    wait_budget = cutover_lock_wait_budget(
        args, source_replacement=source_replacement, reconcile_existing=reconcile_existing,
    )
    if not acquired:
        deadline = clock.monotonic() + wait_budget
        while (remaining := deadline - clock.monotonic()) > 0:
            clock.sleep(min(0.5, remaining))
            acquired = routing_lock.acquire()
            if acquired:
                break
    if not acquired:
        holder_pid = read_holder_pid(routing_lock_path)
        holder_note = f" (held by pid {holder_pid})" if holder_pid else ""
        print(
            "agent-dispatch: another process is concurrently starting or "
            f"cutting over a coordinator on this host{holder_note}; refusing "
            f"to race it for the active route after waiting {wait_budget:g}s for it to "
            "finish. Retry once it finishes, or -- if that process is "
            "genuinely wedged, not just slow -- terminate it externally "
            "first.",
            file=sys.stderr,
        )
        return None
    return routing_lock


def admit_cutover_route(
    root: Path, *, source_replacement: bool, reconcile_existing: bool, recover: bool,
) -> dict[str, Any] | None:
    ordinary = not (source_replacement or reconcile_existing)
    admitted = None if ordinary else require_routed_owner(root)
    if not recover and (error := config.reconcile_route_error(
        root, recover_empty=ordinary, source_recovery_table=admitted if source_replacement else None,
    )):
        raise CoordinatorTokenContextError(error)
    return admitted


def reconcile_options(
    cfg: config.Config, route: Path, *, token: str | None, environment: dict[str, str],
    timeout: float, admitted_table: dict[str, Any] | None,
) -> dict[str, Any]:
    from .coordinator_observation import observe
    from .source_start import require_selected_generation

    expected_table = routing.read_table(route, strict=True) or {}
    if admitted_table is not None and expected_table != admitted_table:
        raise CoordinatorTokenContextError("coordinator route changed after Windows token admission")

    def observe_route() -> dict[str, Any]:
        return observe(
            cfg, route, run_dir=config.run_dir(), token=token,
            environment=environment, timeout=timeout, require_behavior=False,
        )

    observe_route()
    if (routing.read_table(route, strict=True) or {}) != expected_table:
        raise RuntimeError("coordinator preflight route changed")

    def confirm_inactive(_table: dict[str, Any]) -> bool:
        return observe_route() == {"state": "inactive", "generation": None}

    return {
        "verify_selected": require_selected_generation, "start_if_missing": False,
        "confirm_inactive": confirm_inactive, "expected_table": expected_table,
    }
