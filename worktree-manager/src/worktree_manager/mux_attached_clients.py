"""Bounded, round-robin attachment observations for managed mux sessions.

Probe failures preserve stored counts; identity-guarded updates cannot
overwrite concurrent session replacements or tombstones.
"""

from __future__ import annotations

import logging
import subprocess
import time
from collections.abc import Callable
from typing import Any

from agent_procutil import no_window_flags
from agent_remote_driver import mux_inventory
from agent_remote_driver.mux_observation import _data_dir as _psmux_data_dir
from agent_remote_driver.mux_observation_types import ObservationUnavailable

from . import mux_discovery
from .mux_mapping_registry import MuxMappingRegistry

# Completion-based: the next cycle starts this long after the previous one ends.
ATTACHED_CLIENT_OBSERVATION_INTERVAL_S = 60.0

PsmuxInventory = Callable[[], dict[str, tuple[str, int]]]


def mux_attached_clients(
    mux_bin: str, session: str, timeout_s: float = 1.0, *, mux_args: list[str] | tuple[str, ...] = (),
    psmux_inventory: PsmuxInventory | None = None,
) -> int | None:
    """Bounded, best-effort count of clients currently attached to
    ``session`` (``list-clients``, supported by both tmux and psmux).

    Returns ``None`` on any probe failure (exception, timeout, or a nonzero
    exit) -- an *unknown* count, not a confirmed zero. The caller treats
    ``None`` as "skip this refresh": a transient probe hiccup must never
    stomp a previously-observed, real attached-client count with a
    misleading ``0`` (see #4564 -- the field this closes). Only a clean,
    zero-exit ``list-clients`` call is trusted to report the real count,
    including a genuine zero (an empty-but-successful listing).

    ``psmux_inventory`` optionally supplies a shared native inventory for a
    psmux session whose rendezvous is missing (see :class:`CycleInventory`)."""
    if not mux_discovery.passive_cli_supported(mux_bin):
        if mux_args:
            return None
        observation = mux_discovery.observe_psmux(
            session, timeout=min(timeout_s, 5), _inventory=psmux_inventory,
        )
        return observation.clients if observation.status == "present" else None
    try:
        result = subprocess.run(
            [mux_bin, *mux_args, "list-clients", "-t", session],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            creationflags=no_window_flags(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logging.getLogger(__name__).warning(
            "Mux attachment probe failed using %s for %s: %s", mux_bin, session, exc
        )
        return None
    if result.returncode != 0 or (result.stderr or "").strip():
        logging.getLogger(__name__).debug(
            "Mux attachment probe using %s for %s exited with code %s",
            mux_bin, session, result.returncode,
        )
        return None
    stdout = result.stdout or ""
    return len([line for line in stdout.splitlines() if line.strip()])


def refresh_attached_clients(
    registry: MuxMappingRegistry, current: dict[str, Any], timeout_s: float = 1.0,
    *, psmux_inventory: PsmuxInventory | None = None,
) -> dict[str, Any]:
    """Refresh ``attached_clients`` with one bounded probe. Legacy entries
    use ``list-clients``; discovered entries use identity-aware enumeration
    and retire confirmed absence even when no new status render arrives.
    Returns the (possibly updated) mapping dict; a probe failure (``None``)
    or an unchanged count is a no-op. A retired or superseded mapping may
    leave the returned snapshot stale; the registry remains authoritative.

    The actual persist goes through
    :meth:`~worktree_manager.mux_mapping_registry.MuxMappingRegistry.
    update_attached_clients`, an atomic identity-guarded single-field update
    -- ``list-clients`` can block for up to several
    seconds, long enough for a concurrent ``register()`` to replace this
    mapping's ``mux_session`` at the SAME revision (a case ``register()``'s
    own monotonic-revision guard deliberately permits, so it does not
    reject this on its own). Writing the stale whole-entry snapshot back
    after that race would silently resurrect the superseded session;
    ``update_attached_clients`` re-verifies identity and persists only the
    one field, atomically, so a superseded refresh is correctly abandoned
    instead."""
    if current.get("native_session_incarnation"):
        native = mux_discovery.confirm_native_session(
            current, connected_only=False, timeout_s=timeout_s, require_worktree_path=False,
            psmux_inventory=psmux_inventory,
        )
        if not native.get("applied"):
            if native.get("reason") == "session-absent":
                mux_discovery.retire_missing_mapping(registry, current)
            return current
        observed = native["attached_clients"]
    else:
        observed = mux_attached_clients(
            current["mux_bin"], current["mux_session"], timeout_s, psmux_inventory=psmux_inventory,
        )
    if observed is None or observed == current.get("attached_clients"):
        return current
    result = registry.update_attached_clients(
        current["project"],
        current["worktree_id"],
        observed,
        mapping_revision=current["mapping_revision"],
        mux_session=current["mux_session"],
        session_incarnation=current.get("session_incarnation"),
    )
    if not result.get("applied"):
        return current
    updated = dict(current)
    updated["attached_clients"] = observed
    return updated


class CycleInventory:
    """At most one native psmux inventory per observation cycle.

    A psmux probe whose rendezvous is missing needs complete native coverage
    before it can report absence. On its own, ``observe_psmux`` re-takes a
    full process-table snapshot and re-reads every registration until its
    deadline whenever coverage is incomplete, independently for every probe.
    Sharing one bounded single-shot snapshot across a cycle's probes mirrors
    ``observe_psmux_many``. A failed or exhausted snapshot raises
    :class:`ObservationUnavailable`, which every caller treats as unknown,
    never as absence, so retirement still requires a complete inventory.
    """

    def __init__(self, deadline: float) -> None:
        self._deadline = deadline
        self._attempted = False
        self._snapshot: dict[str, tuple[str, int]] | None = None

    def __call__(self) -> dict[str, tuple[str, int]]:
        if not self._attempted:
            self._attempted = True
            remaining = self._deadline - time.monotonic()
            if remaining > 0:
                try:
                    self._snapshot = mux_inventory.observe_registrations(
                        timeout=min(1.0, remaining), data_dir=_psmux_data_dir(),
                    )
                except (OSError, ValueError, ObservationUnavailable):
                    self._snapshot = None
        if self._snapshot is None:
            raise ObservationUnavailable("Native coverage unavailable")
        return self._snapshot


class AttachedClientObserver:
    """Round-robin observation with at most two probes and a shared
    two-second budget per observation cycle. Keep the cursor on the resident
    runtime so large fleets converge over successive cycles without
    increasing the added drain latency with the number of mappings.
    Attempt cadence is independent of monitor availability or publication
    success and begins ``ATTACHED_CLIENT_OBSERVATION_INTERVAL_S`` after the
    previous attempt completes. Probes in one cycle share one native psmux
    inventory (:class:`CycleInventory`)."""

    def __init__(self) -> None:
        self._last_key: tuple[str, str] | None = None
        self._next_attempt_at = 0.0

    def observe(self, registry: MuxMappingRegistry) -> None:
        if time.monotonic() < self._next_attempt_at:
            return
        try:
            self._observe_cycle(registry)
        finally:
            self._next_attempt_at = time.monotonic() + ATTACHED_CLIENT_OBSERVATION_INTERVAL_S

    def _observe_cycle(self, registry: MuxMappingRegistry) -> None:
        entries = [
            (key, entry)
            for key, entry in sorted(registry.snapshot().items())
            if entry["live"]
        ]
        if not entries:
            return
        start = next(
            (i for i, (key, _) in enumerate(entries) if self._last_key is None or key > self._last_key),
            0,
        )
        deadline = time.monotonic() + 2.0
        inventory = CycleInventory(deadline)
        for offset in range(min(2, len(entries))):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            key, entry = entries[(start + offset) % len(entries)]
            refresh_attached_clients(
                registry, entry, timeout_s=min(1.0, remaining), psmux_inventory=inventory,
            )
            self._last_key = key
