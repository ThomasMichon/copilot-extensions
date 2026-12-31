"""Worktrees consumer adapters for the canonical Driver mux observations."""

from __future__ import annotations

import contextlib
import contextvars
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from agent_remote_driver import mux_inventory, mux_observation
from agent_remote_driver.mux_observation_types import ObservationUnavailable

from .mux_list_result import MuxObservationUnavailable

if TYPE_CHECKING:
    from .sessions import MuxInfo

_DEFAULT_LIST_PSMUX = mux_observation.list_psmux
_DEFAULT_OBSERVE_PSMUX_MANY = mux_observation.observe_psmux_many
SWEEP_SNAPSHOT_MAX_AGE_SECONDS = 5.0


@dataclass
class _SweepDisplayCache:
    snapshot: tuple[Path, str, dict[str, tuple[str, int, str]], float] | None = None
    last_reuse_collected_at: float | None = None
    bypass: bool = False


_SWEEP_DISPLAY: contextvars.ContextVar[_SweepDisplayCache | None] = contextvars.ContextVar(
    "psmux_sweep_display_cache", default=None,
)
_LAST_UNKNOWN_REASONS: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "psmux_last_unknown_reasons", default=None,
)


@contextlib.contextmanager
def sweep_display_scope() -> Iterator[None]:
    """Share one complete native PSMux membership observation across a monitor sweep."""
    if _SWEEP_DISPLAY.get() is not None:
        yield
        return
    token = _SWEEP_DISPLAY.set(_SweepDisplayCache())
    try:
        yield
    finally:
        _SWEEP_DISPLAY.reset(token)


@contextlib.contextmanager
def bypass_sweep_display_scope() -> Iterator[None]:
    """Force fresh point/display mux observation (e.g., for explicit point refreshes)."""
    cache = _SWEEP_DISPLAY.get()
    if cache is None:
        yield
        return
    previous = cache.bypass
    cache.bypass = True
    try:
        yield
    finally:
        cache.bypass = previous


def in_sweep_display_scope() -> bool:
    cache = _SWEEP_DISPLAY.get()
    return cache is not None and not cache.bypass


def _valid_session_name(session: str) -> bool:
    return (
        isinstance(session, str)
        and bool(session)
        and len(session) <= 200
        and not session.startswith(".")
        and not session.endswith(".")
        and all(
            char.isalnum() or char in "_-." or (
                ord(char) > 127 and char.isprintable() and not char.isspace()
            )
            for char in session
        )
    )


def list_session_memberships_for_sweep(*, timeout: float = 1.0) -> dict[str, tuple[int, str]] | None:
    """List PSMux memberships once and seed the active sweep display cache on success."""
    from agent_remote_driver.mux_observation import _data_dir, _namespace

    collected_at = time.monotonic()
    try:
        root = _data_dir()
        namespace = _namespace()
        prefix = namespace + "__" if namespace else ""
        inventory = mux_inventory.observe_memberships(timeout=timeout, data_dir=root)
    except (OSError, ValueError, ObservationUnavailable):
        return None
    cache = _SWEEP_DISPLAY.get()
    if cache is not None and not cache.bypass:
        cache.snapshot = (root, namespace, inventory, collected_at)
        cache.last_reuse_collected_at = None
    return {
        name: (clients, incarnation)
        for base, (name, clients, incarnation) in inventory.items()
        if base == prefix + name
    }


def last_display_snapshot_age() -> float | None:
    """Return elapsed seconds since the sweep snapshot reused by the last display_status()."""
    cache = _SWEEP_DISPLAY.get()
    if cache is None or cache.last_reuse_collected_at is None:
        return None
    return max(0.0, time.monotonic() - cache.last_reuse_collected_at)


def observe(*, timeout: float = 5) -> dict[str, int]:
    from agent_remote_driver.mux_observation import _data_dir, _namespace

    try:
        namespace = _namespace()
        prefix = namespace + "__" if namespace else ""
        memberships = mux_inventory.observe_memberships(timeout=timeout, data_dir=_data_dir())
        return {
            name: clients
            for base, (name, clients, _incarnation) in memberships.items()
            if base == prefix + name
        }
    except (ObservationUnavailable, ValueError) as exc:
        raise MuxObservationUnavailable(str(exc)) from exc


def display_status(worktree_ids: list[str], *, timeout: float = 5) -> dict[str, MuxInfo]:
    from agent_remote_driver.mux_observation import (
        _data_dir, _namespace, last_inventory_errors, observe_psmux_many,
    )

    from .sessions import MuxInfo, mux_session_name

    _LAST_UNKNOWN_REASONS.set(None)
    unknown_reasons: dict[str, str] = {}
    cache = _SWEEP_DISPLAY.get()
    if cache is not None:
        cache.last_reuse_collected_at = None
    if (
        cache is not None
        and not cache.bypass
        and cache.snapshot is not None
        and observe_psmux_many is _DEFAULT_OBSERVE_PSMUX_MANY
    ):
        cached_root, cached_namespace, memberships, collected_at = cache.snapshot
        age = time.monotonic() - collected_at
        if age < 0 or age > SWEEP_SNAPSHOT_MAX_AGE_SECONDS:
            cache.snapshot = None
        else:
            try:
                current_root = _data_dir()
                current_namespace = _namespace()
            except ValueError:
                current_root = None
                current_namespace = None
            if current_root == cached_root and current_namespace == cached_namespace:
                cache.last_reuse_collected_at = collected_at
                prefix = cached_namespace + "__" if cached_namespace else ""
                other_ns_names: set[str] | None = None
                if not cached_namespace:
                    other_ns_names = {
                        name
                        for base, (name, _clients, _incarnation) in memberships.items()
                        if base != name
                    }
                result: dict[str, MuxInfo] = {}
                for wt_id in worktree_ids:
                    session = mux_session_name(wt_id)
                    if not _valid_session_name(session):
                        result[wt_id] = MuxInfo(observed=False)
                        unknown_reasons[wt_id] = "unsupported-target"
                        continue
                    base = prefix + session
                    entry = memberships.get(base)
                    if entry is not None:
                        result[wt_id] = MuxInfo(exists=True, clients=entry[1])
                    elif other_ns_names is not None and session in other_ns_names:
                        result[wt_id] = MuxInfo(observed=False)
                        unknown_reasons[wt_id] = "other-namespace"
                    else:
                        result[wt_id] = MuxInfo(exists=False, clients=0)
                if unknown_reasons:
                    _LAST_UNKNOWN_REASONS.set(unknown_reasons)
                return result

    observations = observe_psmux_many([mux_session_name(wt_id) for wt_id in worktree_ids], timeout=timeout)
    inventory_errors = last_inventory_errors()
    result = {}
    for wt_id in worktree_ids:
        session_name = mux_session_name(wt_id)
        observed = observations[session_name]
        if observed.status not in {"present", "absent"}:
            result[wt_id] = MuxInfo(observed=False)
            reason = observed.reason or "unknown"
            inv_error = inventory_errors.get(session_name, "")
            if reason == "native-query-unavailable" and inv_error:
                reason = f"{reason}: {inv_error}"
            unknown_reasons[wt_id] = reason
        else:
            result[wt_id] = MuxInfo(
                exists=observed.status == "present",
                clients=observed.clients if observed.status == "present" else 0,
            )
    if unknown_reasons:
        _LAST_UNKNOWN_REASONS.set(unknown_reasons)
    return result


def session_status(
    worktree_ids: list[str], *, strict: bool = False, timeout: float = 5,
) -> dict[str, MuxInfo]:
    """Keep unknown rows out of authoritative liveness and recovery callers."""
    from .sessions import MuxInfo, mux_session_name

    deadline = time.monotonic() + min(timeout, 5)
    display_budget = min(timeout, 1) if strict else min(timeout, 5)
    _LAST_UNKNOWN_REASONS.set(None)
    with bypass_sweep_display_scope():
        result = display_status(worktree_ids, timeout=display_budget)
    if strict and any(not info.observed for info in result.values()):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MuxObservationUnavailable("Native mux presence observation timed out")
        inventory = observe(timeout=remaining)
        for wt_id, info in result.items():
            if not info.observed:
                name = mux_session_name(wt_id)
                result[wt_id] = MuxInfo(exists=name in inventory, clients=inventory.get(name, 0))
    unobserved = [wt_id for wt_id, info in result.items() if not info.observed]
    if unobserved:
        reasons = _LAST_UNKNOWN_REASONS.get() or {}
        details = [
            f"{wt_id}={reasons[wt_id]}" if wt_id in reasons else wt_id
            for wt_id in unobserved[:5]
        ]
        if len(unobserved) > 5:
            details.append(f"+{len(unobserved) - 5} more")
        raise MuxObservationUnavailable(
            f"Native mux presence observation is unavailable ({'; '.join(details)})"
        )
    return result


def named_session_exists(session_name: str, *, timeout: float = 5) -> bool:
    """Observe an exact caller-supplied PSMux session name with full diagnostics."""
    from agent_remote_driver.mux_observation import (
        last_inventory_errors, observe_psmux_many,
    )

    budget = min(timeout, 5)
    observations = observe_psmux_many([session_name], timeout=budget)
    observed = observations.get(session_name)
    if observed is not None and observed.status in {"present", "absent"}:
        return observed.status == "present"
    inventory_errors = last_inventory_errors()
    reason = (observed.reason if observed is not None else "") or "unknown"
    inv_error = inventory_errors.get(session_name, "")
    if reason == "native-query-unavailable" and inv_error:
        reason = f"{reason}: {inv_error}"
    raise MuxObservationUnavailable(
        f"Native mux presence observation is unavailable ({session_name}={reason})"
    )


def list_session_counts(*, timeout: float = 5.0) -> dict[str, int] | None:
    from agent_remote_driver.mux_observation import list_psmux

    observed = list_psmux(timeout=timeout) if list_psmux is _DEFAULT_LIST_PSMUX else list_psmux()
    if observed is None or any(o.status not in {"present", "absent"} for o in observed.values()):
        return None
    result: dict[str, int] = {}
    for name, observation in observed.items():
        if observation.status == "present":
            if observation.clients is None:
                return None
            result[name] = observation.clients
    return result


def active_pane(session_name: str) -> str | None:
    from agent_remote_driver.mux_observation import observe_psmux

    observed = observe_psmux(session_name)
    active = [p.pane_id for p in observed.panes if p.active and not p.dead]
    return active[0] if observed.status == "present" and len(active) == 1 else None
