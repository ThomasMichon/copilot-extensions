"""Owner-liveness tether for the daemon's own generation: self-retire when
superseded.

Thin adapter over the shared ``single_instance_lease`` supersession decision
(extracted from this module -- copilot-extensions #737). Detachment (a
zero-downtime redeploy stands the new daemon up beside the old and flips a
routing table so clients follow it) can leave a *demoted* daemon running with
nothing to shut it down; a daemon that observes it has been superseded by a live,
strictly-newer generation drains and exits on its own instead of lingering.

This module keeps agent-bridge's ``is_superseded(config_dir, ...)`` shape -- it
reads the routing table via ``zdd`` and delegates the pure, fail-safe decision to
the library, which returns ``True`` only when the ``active`` entry is a
*different* pid, at a *strictly higher* generation, that is *actually listening*.
Every ambiguous state returns ``False`` (stay alive). The genuinely-active daemon
always reads its own pid as ``active`` and therefore can never self-retire.
"""

from __future__ import annotations

import os
from typing import Any, Callable

from single_instance_lease import is_listening as _is_listening
from single_instance_lease import is_superseded as _lib_is_superseded
from zdd import routing

_ReadTable = Callable[[Any], "dict[str, Any] | None"]
_IsListening = Callable[[str, int], bool]
_ForwardIsLive = Callable[["dict[str, Any]"], bool]

__all__ = [
    "_is_listening", "cutover_transition_owns_retirement",
    "initial_self_retire_status", "is_replaced_by_forward",
    "is_superseded", "retire_check",
    "slot_descriptor",
]


def is_superseded(
    config_dir: Any,
    my_pid: int,
    my_generation: int,
    *,
    read_table: _ReadTable = routing.read_table,
    is_listening: _IsListening = _is_listening,
    forward_is_live: _ForwardIsLive | None = None,
) -> bool:
    """Has a live, strictly-newer daemon generation superseded us?

    Reads the routing table via ``read_table(config_dir)`` (``zdd.routing`` by
    default) and delegates the fail-safe decision to the shared
    ``single_instance_lease`` primitive. ``read_table`` and ``is_listening`` are
    injected for testing; any error surfaced by ``read_table`` bubbles up to the
    caller (the daemon's guarded loop treats a raised check as "stay alive").
    """
    table = read_table(config_dir)
    if _replaced_by_forward(table, is_listening, forward_is_live):
        return True
    return bool(_lib_is_superseded(
        table, my_pid, my_generation, is_listening=is_listening
    ))


def cutover_transition_owns_retirement(config_dir: Any) -> str | None:
    """Return a deferral reason while a rollback-capable cutover owns the route."""
    from pathlib import Path
    from zdd import breadcrumb, cutover_lock

    root = Path(config_dir)
    if breadcrumb.breadcrumb_path(root).exists():
        return "Cutover breadcrumb present; deferring self-retire until cutover settles"
    if cutover_lock.lock_path(root).exists():
        probe = cutover_lock.CutoverLock(root)
        try:
            probe.acquire(timeout=0.0)
        except cutover_lock.CutoverLockedError:
            return "Cutover lock held; deferring self-retire until cutover settles"
        except OSError:
            return "Cutover lock unreadable; deferring self-retire"
        else:
            probe.release()
    return None


def retire_check(
    config_dir: Any, my_pid: int, my_generation: int, count_active: Callable[[], int],
) -> tuple[bool, bool, str]:
    """``(superseded, ready_to_retire, why)`` for one self-retire poll.

    A route an explicit live forward replaced retires at once: the daemon's
    only registrations are the ones it took from the host, so waiting for them
    to go idle would never end. A newer generation waits for idle
    (``count_active()`` -- only called when superseded -- reaching 0), and
    defers while a rollback-capable cutover (breadcrumb or held cutover lock)
    still owns the transition."""
    if is_replaced_by_forward(config_dir):
        return True, True, "Route replaced by a live forward (not waiting for idle registrations)"
    if not is_superseded(config_dir, my_pid, my_generation):
        return False, False, ""
    defer_reason = cutover_transition_owns_retirement(config_dir)
    if defer_reason is not None:
        return True, False, defer_reason
    return True, count_active() == 0, "Superseded by a live newer generation and idle"


def is_replaced_by_forward(
    config_dir: Any,
    *,
    read_table: _ReadTable = routing.read_table,
    is_listening: _IsListening = _is_listening,
    forward_is_live: _ForwardIsLive | None = None,
) -> bool:
    """Has a live explicit forwarded host bridge replaced this daemon's route?"""
    return _replaced_by_forward(read_table(config_dir), is_listening, forward_is_live)


def _forward_answers_health(active: dict[str, Any]) -> bool:
    from .routing_state import probe_forwarded_route

    return probe_forwarded_route(active) is None


def _replaced_by_forward(
    table: Any, is_listening: _IsListening, forward_is_live: _ForwardIsLive | None = None,
) -> bool:
    """A venue launcher re-pointed the route at the host bridge's live forward.

    Only an explicit ``"forwarded": true`` entry with no ``pid`` counts (no
    daemon publishes one), and only while the forward accepts connections and
    a bridge answers ``/health`` through it. A tunnel listener alone is not
    enough: retiring to a forward whose far end is gone strands the machine
    with no bridge at all.
    """
    active = table.get("active") if isinstance(table, dict) else None
    if not isinstance(active, dict) or active.get("forwarded") is not True:
        return False
    if active.get("pid") is not None:
        return False
    try:
        port = int(active.get("port") or 0)
    except (TypeError, ValueError):
        return False
    bind = active.get("bind") or "127.0.0.1"
    if port <= 0 or not isinstance(bind, str) or not is_listening(bind, port):
        return False
    return bool((forward_is_live or _forward_answers_health)(active))


_DEFAULT_SELF_RETIRE_STATUS: dict[str, Any] = {
    "enabled": False,
    "armed": False,
    "generation": None,
    "superseded": False,
    "confirms": 0,
}


def initial_self_retire_status() -> dict[str, Any]:
    """Status for a just-started, not-yet-armed self-retire loop.

    Set at loop start (before the arm-wait completes) so ``"enabled"`` is
    visible on ``/health`` immediately -- not only once armed, which can take
    up to ~5 minutes (the arm-wait ceiling) on a promoted cutover daemon.
    """
    status = dict(_DEFAULT_SELF_RETIRE_STATUS)
    status["enabled"] = True
    return status


def slot_descriptor(
    config_dir: Any,
    *,
    read_table: _ReadTable = routing.read_table,
    self_retire_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Render this daemon's own slot-ownership view for ``/health``.

    process-slot-ownership Phase 5 (private-downstream-repo): "doctor"/"activity"/cockpit
    render ``process -> slot -> owner -> alive?`` -- the routing table's
    ``active``/``previous`` entries are the *slot*, this process's own pid is
    the candidate *owner*, and the self-retire loop's own live status dict is
    the *alive?* liveness-monitoring answer. Read-only and best-effort: any
    failure to read the routing table degrades to an empty ``active``/
    ``previous`` rather than failing the whole ``/health`` response.

    Deliberately mirrors agent-dispatch's ``_slot_descriptor`` shape (same
    ``pid``/``role``/``active``/``previous``/``self_retire`` keys) with one
    intentional omission: agent-dispatch also publishes a continuous
    ``abandoned_passive_reap`` loop status, because its coordinator runs that
    reap as an in-process background task. agent-bridge's equivalent
    abandoned-passive reap (#5195) runs once, in the separate short-lived
    ``deploy`` CLI process, *before* this daemon's own process even starts --
    there is no in-process loop here to report a live status for, so adding
    that key would fabricate a liveness signal that does not exist. A
    cross-process persisted "last reap outcome" is a distinct, larger design
    (a new file + writer + reader) left as a possible follow-up, not bundled
    into this observability parity slice.
    """
    my_pid = os.getpid()
    try:
        table = read_table(config_dir) or {}
    except Exception:
        table = {}
    active = table.get("active") if isinstance(table, dict) else None
    previous = table.get("previous") if isinstance(table, dict) else None
    active_pid = active.get("pid") if isinstance(active, dict) else None
    if (
        not isinstance(active_pid, int)
        or isinstance(active_pid, bool)  # bool is an int subclass -- exclude it
        or active_pid <= 0
    ):
        # No usable pid to compare against (missing/null/malformed entry) --
        # cannot answer the owner question either way.
        role = "unknown"
    elif active_pid == my_pid:
        role = "active"
    else:
        role = "passive"
    return {
        "pid": my_pid,
        "role": role,
        "active": active if isinstance(active, dict) else None,
        "previous": previous if isinstance(previous, dict) else None,
        "self_retire": dict(self_retire_status)
        if self_retire_status
        else dict(_DEFAULT_SELF_RETIRE_STATUS),
    }
