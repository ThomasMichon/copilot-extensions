"""Fenced application of remote Session Host recovery outcomes.

Startup recovery inspects far-side Session Host authority with awaits in
between, so by the time an outcome arrives the session's indexed launch may
have been retired or replaced -- by this bridge, or by another bridge sharing
the same index file. Every outcome is therefore applied against FRESH durable
state, compared by launch identity under the index's cross-process lock. A late
outcome about a launch that is no longer indexed changes nothing, and cleanup
touches only the handles captured for the inspected launch, so a replacement's
record, forward, relays and target locks survive.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .session_manager import log

if TYPE_CHECKING:
    from .session_manager import Session, SessionManager

__all__ = ["LaunchHandles", "apply_remote_recovery_outcome", "capture_launch_handles"]

LaunchHandles = tuple[Any, tuple[Any, ...]]


def capture_launch_handles(manager: SessionManager, session_id: str) -> LaunchHandles:
    """The forward and relays installed for a session's launch right now."""
    return manager._forwards.get(session_id), tuple(manager._relays.get(session_id, ()))


def _same_handles(left: LaunchHandles, right: LaunchHandles) -> bool:
    return left[0] is right[0] and len(left[1]) == len(right[1]) and all(
        a is b for a, b in zip(left[1], right[1])
    )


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

    def hold() -> None:
        manager._remote_recovery_inconclusive.add(sid)

    try:  # A late outcome must not touch the target lock either.
        manager._fence_launch(sid, existing)
    except LaunchFencePendingError as exc:
        if not exc.superseded:
            raise
        _late(sid)
        return 0
    try:
        pre_held = _reclaim_target_lock(manager, session)
    except Exception as exc:
        if manager._hold_if_current(sid, existing, hold):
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
        if pre_held is False:
            _drop_reclaimed_lock(manager, session)
        _late(sid)
        return 0
    return 1 if existing is None else 0


async def _apply_absent(
    manager: SessionManager, session: Session, existing: Any, status: str,
    handles: LaunchHandles,
) -> None:
    from .session_host_launch_fence import LaunchFencePendingError

    sid = session.session_id
    unchanged = False

    def settle() -> None:
        # Admitted: the inspected launch is retired durably, and its
        # session-keyed state is released under the same fence.
        nonlocal unchanged
        manager._release_container_lock(sid)
        manager._release_unprotected_codespace_lock(sid)
        manager._set_container_launch_pending(sid, False)
        manager._remote_recovery_inconclusive.discard(sid)
        manager._remote_recovery_skipped.discard(sid)
        if existing is None:
            return
        manager._disconnected_reattach_failures.pop(sid, None)
        unchanged = _same_handles(capture_launch_handles(manager, sid), handles)
        if not unchanged:
            # Detached under the fence: a replacement's handles stay installed.
            manager._detach_launch_handles(sid, *handles)

    try:
        manager._fence_launch(sid, existing, retire=True, apply=settle)
    except LaunchFencePendingError as exc:
        if not exc.superseded:
            raise
        _late(sid)
        return
    if existing is None:
        return
    if unchanged:
        # Nothing awaited since the fence admitted these exact handles, and
        # the ordinary teardown detaches them before its first await.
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
    handles: LaunchHandles,
) -> int:
    """Apply one inspection outcome; returns how many records it newly recovered.

    Every outcome is fenced to the inspected launch; a fence that cannot be
    completed raises ``LaunchFencePendingError`` for the caller to hold.
    """
    sid = session.session_id
    if status == "live" and record is not None:
        return _apply_live(manager, session, existing, record)
    if status in ("dead", "missing"):
        await _apply_absent(manager, session, existing, status, handles)
    elif status == "unknown":
        def hold_unknown() -> None:
            manager._remote_recovery_skipped.discard(sid)
            manager._remote_recovery_inconclusive.add(sid)

        manager._hold_if_current(sid, existing, hold_unknown)
    elif status == "skipped":
        manager._hold_if_current(sid, existing, lambda: manager._remote_recovery_skipped.add(sid))
    return 0
