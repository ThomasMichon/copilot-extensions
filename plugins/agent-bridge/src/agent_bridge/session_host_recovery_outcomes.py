"""Session Host recovery outcomes, applied under the session's launch lock.

Startup recovery inspects far-side Session Host authority (read-only) with
awaits in between. Applying an outcome is a launch-bound operation, so it
holds the session's launch lock (see ``session_host_launch_fence``): reused
when the calling operation already holds it, skipped when another operation
is in flight -- that operation owns the launch, and a later pass re-inspects
it. Under the lock it first re-verifies the inspected session is still the
live one -- an end that ran during the inspection removed it and retired its
launch, and must not be undone -- and that no other operation has held its
launch lock since the inspection began (the lock's epoch): an operation that
ran in between owns whatever it left, even with no index row to compare, so
the outcome is stale and is dropped whole. The outcome then commits once through the
index's compare-and-set, so a launch another bridge replaced or retired since
the inspection is left as it is: its record, forward, relays and target
locks survive.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from .session_manager import log

if TYPE_CHECKING:
    from .session_manager import Session, SessionManager

__all__ = [
    "LaunchHandles", "apply_remote_recovery_outcome", "capture_launch_handles",
    "reserve_retiring_target",
]

LaunchHandles = tuple[Any, tuple[Any, ...]]


def capture_launch_handles(manager: SessionManager, session_id: str) -> LaunchHandles:
    """The forward and relays installed for a session's launch right now."""
    return manager._forwards.get(session_id), tuple(manager._relays.get(session_id, ()))


def _late(session_id: str) -> None:
    log.info("Session Host record for %s changed during recovery; "
             "ignoring the late outcome", session_id)


def _named(value: object) -> str | None:
    if isinstance(value, dict):
        name = value.get("name")
        if isinstance(name, str) and name:
            return name
    return None


def _reclaim_target_lock(manager: SessionManager, session: Session) -> bool | None:
    """Re-acquire a live launch's same-machine target lock.

    Returns ``None`` when the target has no lock, otherwise whether the lock
    was already held by this session before the call.
    """
    sid = session.session_id
    container = _named(session.target.container)
    if container is not None:
        held = sid in manager._container_lock_sessions
        manager._acquire_container_lock(sid, container)
        return held
    codespace = _named(session.target.codespace)
    if codespace is not None:
        # The daemon's in-memory TargetLock bookkeeping is lost across a
        # restart, so a live CodeSpace host re-acquires its lock too.
        held = sid in manager._codespace_lock_sessions
        manager._acquire_codespace_lock(sid, codespace)
        return held
    return None


def _retiring_venue(manager: SessionManager, rec: Any) -> tuple[str, str] | None:
    """The locked venue of a retiring far-side launch: its own endpoint first."""
    kind = str(getattr(rec, "boundary", "") or "")
    if kind not in {"container", "codespace"}:
        return None  # a mesh SSH launch has no same-machine target lock
    name = (getattr(rec, "endpoint", None) or {}).get(kind)
    if isinstance(name, str) and name:
        return kind, name
    session = manager._sessions.get(rec.session_id)
    if session is None:
        return None
    named = _named(getattr(session.target, kind))
    return None if named is None else (kind, named)


def _retained_custody(manager: SessionManager, session_id: str) -> bool:
    """Whether a retained or acquisition-held launch keeps its own custody."""
    held = getattr(manager._db, "retained_recovery_held", None)
    if not callable(held):
        return False
    try:
        return bool(held(session_id))
    except Exception:  # unreadable custody: reserve, the safe side
        return False


def reserve_retiring_target(manager: SessionManager, rec: Any) -> bool | None:
    """Hold a retiring far-side launch's same-machine target lock.

    The reservation is an invariant of "the durable row is ``retiring`` and its
    stop is unconfirmed": every commit of the marker and every refusal that
    leaves a retiring row standing goes through here
    (``_fence_launch``), as do the startup and recovery passes that find one.
    A restarted daemon holds no TargetLock, and its predecessor's lock names a
    dead PID, so another session or a local CLI could otherwise take the venue
    while the retiring Host may still be running. This acquires the lock under
    the record's session id without rebuilding or adopting the launch, and is
    idempotent. The confirmed retirement releases it
    (``_release_launch_targets``); a re-adoption of the same Host keeps it.
    ``None`` when no lock applies (a local or mesh SSH launch, or a retained
    or acquisition-held launch that keeps its own custody), otherwise whether
    it is held: a venue another owner holds is left to that owner and logged
    once per launch, and a later pass retries.
    """
    from .session_host.host_index import is_retiring, launch_identity

    if not is_retiring(rec):
        return None
    venue = _retiring_venue(manager, rec)
    if venue is None:
        return None
    kind, name = venue
    sid = rec.session_id
    if _retained_custody(manager, sid):
        return None
    refused: set[Any] = vars(manager).setdefault("_retiring_target_refusals", set())
    try:
        if kind == "container":
            manager._acquire_container_lock(sid, name)
        else:
            manager._acquire_codespace_lock(sid, name)
    except (RuntimeError, OSError) as exc:  # TargetBusyError is a RuntimeError
        if launch_identity(rec) not in refused:
            refused.add(launch_identity(rec))
            log.warning(
                "Retiring Session Host for %s cannot reserve %s '%s' (%s); its "
                "stop proceeds and the reservation is retried",
                sid, kind, name, type(exc).__name__,
            )
        return False
    refused.discard(launch_identity(rec))
    return True


def _drop_reclaimed_lock(manager: SessionManager, session: Session) -> None:
    if _named(session.target.container) is not None:
        manager._release_container_lock(session.session_id)
    else:
        manager._release_codespace_lock(session.session_id)


def _apply_live(
    manager: SessionManager, session: Session, existing: Any, record: Any,
) -> int:
    from .session_host_launch_fence import LaunchFencePendingError

    sid = session.session_id
    try:
        pre_held = _reclaim_target_lock(manager, session)
    except Exception as exc:
        if manager._hold_if_current(sid, existing, lambda: manager._remote_recovery_inconclusive.add(sid)):
            log.warning("Live remote Session Host authority for %s could not "
                        "reclaim target ownership (%s)", sid, type(exc).__name__)
        return 0

    def settle() -> None:
        manager._remote_recovery_inconclusive.discard(sid)
        manager._remote_recovery_skipped.discard(sid)

    try:
        manager._fence_launch(sid, existing, replacement=record, apply=settle)
    except LaunchFencePendingError as exc:
        if not exc.superseded:
            raise  # Unproven either way: keep the reclaimed lock; the caller holds.
        if pre_held is False and exc.replaced:
            # Only a different launch (or none) frees the venue; a retiring
            # row keeps the reservation the fence holds for its stop.
            _drop_reclaimed_lock(manager, session)
        _late(sid)
        return 0
    return 1 if existing is None else 0


async def _apply_absent(
    manager: SessionManager, session: Session, existing: Any, status: str,
) -> None:
    from .hosted_transport_launch import hosted_reap_authorized, is_hosted_transport
    from .session_host_launch_fence import LaunchFencePendingError

    sid = session.session_id
    hosted = existing is not None and is_hosted_transport(existing)
    if hosted and not await asyncio.to_thread(hosted_reap_authorized, existing):
        # A far-side verdict is no evidence about a local Host: one still
        # running keeps its launch, unsignalled, and the outcome is held.
        def hold_live_host() -> None:
            manager._remote_recovery_skipped.discard(sid)
            manager._remote_recovery_inconclusive.add(sid)

        if manager._hold_if_current(sid, existing, hold_live_host):
            log.warning("Session Host %s for %s is not confirmed gone; keeping "
                        "its local hosted launch", status, sid)
        return
    # Under the launch lock the installed handles are the inspected launch's
    # whenever the compare-and-set below admits it.
    handles = capture_launch_handles(manager, sid)

    def settle() -> None:
        # Admitted: the inspected launch is retired durably, and its
        # session-keyed state is released with it.
        manager._release_container_lock(sid)
        manager._release_unprotected_codespace_lock(sid)
        manager._set_container_launch_pending(sid, False)
        manager._remote_recovery_inconclusive.discard(sid)
        manager._remote_recovery_skipped.discard(sid)
        if existing is not None:
            manager._disconnected_reattach_failures.pop(sid, None)

    try:
        if hosted:
            # A local hosted record is its child's only custody; a far-side
            # verdict never drops it. Its custody observes every pinned
            # member, retiring the record only once each is confirmed gone.
            await manager._reap_launch(existing, f"Session Host {status}")
            settle()
        else:
            manager._fence_launch(sid, existing, retire=True, apply=settle)
    except LaunchFencePendingError as exc:
        if not exc.superseded:
            raise
        _late(sid)
        return
    if existing is None:
        return
    # Still under the launch lock, so no replacement could install handles
    # meanwhile; stop them outside the index lock.
    if capture_launch_handles(manager, sid) == handles:
        await manager._drop_forward(sid)
    else:
        await manager._stop_launch_handles(sid, *handles)
    if status == "dead":
        log.info("Pruned confirmed-dead remote Session Host for %s", sid)
    else:
        log.info("Pruned confirmed-absent remote Session Host authority for %s", sid)


async def apply_remote_recovery_outcome(
    manager: SessionManager,
    session: Session,
    existing: Any,
    status: str,
    record: Any,
    *,
    epoch: int | None,
) -> int:
    """Apply one inspection outcome; returns how many records it newly recovered.

    ``epoch`` is ``launch_lock_epoch(session)`` read with ``existing``, before
    the inspection's first await. Runs under the session's launch lock (see
    the module docstring). A fence that cannot be completed raises
    ``LaunchFencePendingError`` for the caller to hold.
    """
    from .session_launch_lock import launch_lock_held

    if launch_lock_held(session):
        return await _apply_outcome(manager, session, existing, status, record, epoch)
    if session._lifecycle_lock.locked():
        log.info("A launch-bound operation is in flight for %s; leaving its "
                 "recovery outcome to it", session.session_id)
        return 0
    async with session._lifecycle_lock:
        return await _apply_outcome(manager, session, existing, status, record, epoch)


async def _apply_outcome(
    manager: SessionManager,
    session: Session,
    existing: Any,
    status: str,
    record: Any,
    epoch: int | None,
) -> int:
    from .session_status import SessionStatus

    sid = session.session_id
    if manager._sessions.get(sid) is not session or session.status == SessionStatus.ENDED:
        log.info("Session %s ended during its Session Host recovery inspection; "
                 "ignoring the late outcome", sid)
        return 0
    # Unchanged: the inspecting operation held the lock throughout; one more:
    # only this application's own acquisition. Anything else -- or an epoch
    # read while another operation held the lock -- is a stale outcome.
    generation = getattr(session._lifecycle_lock, "generation", None)
    if epoch is None or generation not in (epoch, epoch + 1):
        log.info("Another launch-bound operation ran for %s during its Session "
                 "Host recovery inspection; ignoring the stale outcome", sid)
        return 0
    if status == "live" and record is not None:
        return _apply_live(manager, session, existing, record)
    if status in ("dead", "missing"):
        await _apply_absent(manager, session, existing, status)
    elif status == "unknown":
        def hold_unknown() -> None:
            manager._remote_recovery_skipped.discard(sid)
            manager._remote_recovery_inconclusive.add(sid)

        manager._hold_if_current(sid, existing, hold_unknown)
    elif status == "skipped":
        manager._hold_if_current(sid, existing, lambda: manager._remote_recovery_skipped.add(sid))
    return 0
