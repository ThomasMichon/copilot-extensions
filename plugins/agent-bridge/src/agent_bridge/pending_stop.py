"""An explicit stop owed to a Host launch this bridge has not reattached yet.

After a bridge restart a live indexed Host has no client until a reattach
adopts it, so its turn can only be cancelled through a connection to that
launch. An explicit stop of such a session first reaches the launch
(:func:`reach`): a bounded reattach lets the stop cancel its turn and settle
before it commits STOPPED. When the launch cannot be reached in time the stop
is reported unconfirmed (:class:`StopUnconfirmedError`) and nothing is
committed. The stop owed is recorded on the launch's index record
(``pending_stop``), which a same-launch recovery keeps, and finished by
:func:`retry_pending_stops` from the startup pass and the heartbeat, which
reach every owed launch at once under one pass budget (:mod:`owned_passes`).
A resume of the session reattaches the launch and cancels the turn the stop
was owed instead of resuming it: the cancel is written on the reattached
client before that client is published (:func:`owed_on_reattach`,
:func:`cancel_owed`), so no admitted prompt can reach the launch ahead of it.
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import logging
import time
from typing import TYPE_CHECKING, Any

from . import owned_passes
from .session_host.host_index import is_retiring, launch_identity
from .session_status import SessionStatus

if TYPE_CHECKING:
    from .session_manager import Session, SessionManager

log = logging.getLogger(__name__)

_KEY = "pending_stop"
# Bound on reaching an unattached launch, availability check included.
_REACH_SECONDS = 20.0
_RETRY_BASE_SECONDS = 30.0
_RETRY_MAX_SECONDS = 300.0


class StopUnconfirmedError(RuntimeError):
    """A stop or interrupt could not reach the turn it must cancel."""

    def __init__(self, session_id: str, reason: str, *, operation: str = "stop") -> None:
        self.session_id = session_id
        self.reason = reason
        super().__init__(f"{operation}_unconfirmed: {session_id}: {reason}")


def is_pending(rec: Any) -> bool:
    extra = getattr(rec, "extra", None)
    return isinstance(extra, dict) and extra.get(_KEY) is True


def attached(session: Session) -> bool:
    """Whether the session has a client that can still deliver a cancel."""
    client = session.client
    return client is not None and bool(getattr(client, "is_running", False))


def _agent_may_run(manager: SessionManager, rec: Any) -> bool:
    if getattr(rec, "boundary", "local") != "local":
        return True  # a far-side launch is proven gone only by its venue
    return bool(manager._rec_child_alive(rec))


def unattached_launch(manager: SessionManager, session: Session) -> Any | None:
    """The indexed launch that may run a turn no client of this bridge can cancel.

    A stopped (dormant) session's detached Host runs no turn, unless the stop
    that should have cancelled it is still owed.
    """
    index = manager._host_index
    if attached(session) or index is None:
        return None
    rec = index.get(session.session_id)
    if rec is None or is_retiring(rec) or not _agent_may_run(manager, rec):
        return None
    return rec if session.background_recovery_enabled or is_pending(rec) else None


async def mark(manager: SessionManager, session_id: str, rec: Any, value: bool) -> Any:
    """Commit ``pending_stop`` on ``rec``'s launch (off the loop); return the indexed record."""
    replacement = dataclasses.replace(rec, extra={**rec.extra, _KEY: value})
    await manager._fence_launch_off_loop(session_id, rec, replacement=replacement)
    return manager._host_index.get(session_id) if manager._host_index is not None else rec


def cleared(manager: SessionManager, session_id: str, rec: Any) -> Any | None:
    """The replacement that discharges a pending stop on ``rec``'s launch, if one is owed."""
    index = manager._host_index
    if rec is None or index is None:
        return None
    current = index.get(session_id)
    if launch_identity(current) != launch_identity(rec) or not is_pending(current):
        return None
    return dataclasses.replace(current, extra={**current.extra, _KEY: False})


async def _venue_down(manager: SessionManager, session: Session, rec: Any) -> bool:
    """Whether a CodeSpace launch's venue is definitively stopped (no wake)."""
    if getattr(rec, "boundary", "local") != "codespace":
        return False
    from .session_host.codespace_transport import CodeSpaceTransport, parse_codespace_target

    name = (getattr(rec, "endpoint", None) or {}).get("codespace")
    if not name:
        cs_target = session.target.codespace
        if not isinstance(cs_target, dict) or not cs_target.get("name"):
            cs_target = parse_codespace_target(session.target.spawn_command or [])
        name = (cs_target or {}).get("name")
    if not isinstance(name, str) or not name:
        raise StopUnconfirmedError(session.session_id, "its CodeSpace identity is unavailable")
    try:
        return not await CodeSpaceTransport(name).reconnect_allowed()
    except Exception as exc:
        reason = "its CodeSpace state is inconclusive"
        raise StopUnconfirmedError(session.session_id, reason) from exc


async def reach(manager: SessionManager, session: Session, rec: Any) -> Any:
    """Attach the session to its indexed launch so an explicit stop can cancel its turn.

    Returns the record the stop commits against: the indexed launch, marked
    ``pending_stop`` until the stop commits. A launch with no turn left to
    cancel (retiring, or confirmed gone) is returned unchanged. Raises
    :class:`StopUnconfirmedError` when the launch may be running a turn this
    bridge cannot cancel within the bound; the launch then keeps its mark.
    The caller holds the session's lifecycle lock.
    """
    from .acquisition_launch_owner import session_association
    from .session_host_launch_fence import LaunchFencePendingError

    sid = session.session_id
    if is_retiring(rec) or not session.acp_session_id:
        return rec
    local = getattr(rec, "boundary", "local") == "local"
    if local and not manager._rec_child_alive(rec):
        return rec  # its agent has exited: no turn is left to cancel
    rec = await mark(manager, sid, rec, True)
    if session_association(manager, session) is not None:
        # A retained acquisition's original owner holds its transport.
        raise StopUnconfirmedError(sid, "its admitted acquisition owner holds its Session Host")
    if local and not manager._rec_host_alive(rec):
        raise StopUnconfirmedError(
            sid, "its Session Host is gone while its agent runs; stop it with reap_host",
        )
    from .session_host.version_mux import HostDisposition, plan_host
    from .session_launch_lock import deadline_scope

    container = session.target.container if isinstance(session.target.container, dict) else {}
    relay = rec.boundary == "container" and container.get("relay_remote_port") is not None
    try:
        async with deadline_scope(asyncio.get_running_loop().time() + _REACH_SECONDS):
            if await _venue_down(manager, session, rec):
                return rec  # a stopped CodeSpace runs no turn
            if not manager._claim_host_record(rec):
                raise StopUnconfirmedError(sid, "another bridge generation holds its Session Host")
            plan = plan_host(
                protocol_version=rec.protocol_version, child_alive=True,
                age_seconds=(time.time() - rec.created_at) if rec.created_at else None,
                stale_reap_seconds=manager._session_host_stale_reap_seconds,
            )
            if plan.disposition is not HostDisposition.REATTACH:
                raise StopUnconfirmedError(
                    sid, f"its Session Host cannot be reattached: {plan.reason}",
                )
            ok = await manager._reattach_one(
                rec, session, new_status=SessionStatus.IDLE,
                refresh_relays=relay, require_relay_ready=relay,
            )
    except (StopUnconfirmedError, LaunchFencePendingError):
        raise
    except (TimeoutError, asyncio.TimeoutError) as exc:
        raise StopUnconfirmedError(sid, "its Session Host did not answer in time") from exc
    except Exception as exc:
        reason = f"its Session Host could not be reattached ({type(exc).__name__})"
        raise StopUnconfirmedError(sid, reason) from exc
    if not ok or not attached(session):
        raise StopUnconfirmedError(sid, "its Session Host could not be reattached")
    current = manager._host_index.get(sid) if manager._host_index is not None else None
    return current if launch_identity(current) == launch_identity(rec) else rec


def still_due(session: Session, rec: Any) -> bool:
    """Whether a retried stop is still owed: a later resume or retirement discharges it."""
    return (
        is_pending(rec) and not session.background_recovery_enabled
        and session.status not in (SessionStatus.FAILED, SessionStatus.ENDED)
    )


def owed_on_reattach(manager: SessionManager, session: Session, rec: Any) -> Any | None:
    """The current record of ``rec``'s launch when a reattach owes it a stop.

    Only a session whose background recovery was re-enabled (a resume) gets
    here with the mark standing; a dormant session's reattach belongs to the
    stop itself, which holds the admission fence while it cancels.
    """
    index = manager._host_index
    current = index.get(session.session_id) if index is not None else None
    if (
        not session.background_recovery_enabled or not is_pending(current)
        or launch_identity(current) != launch_identity(rec)
    ):
        return None
    return current


async def cancel_owed(
    manager: SessionManager, session: Session, client: Any, current: Any,
) -> None:
    """Write the cancel an unconfirmed stop owed on a reattached, unpublished client.

    The caller publishes ``client`` only after this returns, so no admitted
    prompt can be written to the launch ahead of the cancel, and the turn the
    stop was owed is never resumed. The stop is discharged only once the mark
    is durably cleared: a cancel that cannot be written, or a mark that cannot
    be cleared, keeps the stop owed and raises :class:`LaunchFencePendingError`
    (the fence's own refusal, else ``stop``). The reattach then publishes
    nothing, so no new turn can start that a later reattach's owed cancel
    would kill, and nothing prunes or relaunches beside the owed turn until a
    later reattach writes the cancel and clears the mark (the cancel is
    idempotent) or the launch is found gone.
    """
    from .session_host_launch_fence import LaunchFencePendingError

    try:
        await client.cancel_prompt(force=True)
    except Exception as exc:
        log.warning("Could not cancel the turn session %s owes a stop (%s); the stop "
                    "stays owed", session.session_id, type(exc).__name__)
        raise LaunchFencePendingError(session.session_id, "stop", standing=current) from exc
    try:
        await mark(manager, session.session_id, current, False)
    except Exception as exc:
        log.warning("Could not clear the pending stop of session %s (%s); the stop "
                    "stays owed", session.session_id, type(exc).__name__)
        if isinstance(exc, LaunchFencePendingError):
            raise
        raise LaunchFencePendingError(session.session_id, "stop", standing=current) from exc
    log.info("Cancelled the turn of session %s that an unconfirmed stop was owed",
             session.session_id)


async def _retry(manager: SessionManager, sid: str) -> None:
    retry: dict[str, tuple[int, float]] = manager.__dict__.setdefault("_pending_stop_retry", {})
    try:
        await manager.stop_session(sid, force=True, _pending_retry=True)
    except Exception as exc:
        failures = retry.get(sid, (0, 0.0))[0] + 1
        delay = min(_RETRY_MAX_SECONDS, _RETRY_BASE_SECONDS * 2 ** min(failures - 1, 8))
        retry[sid] = (failures, time.monotonic() + delay)
        log.warning("Pending stop of session %s is still unconfirmed (%s); retrying in %.0fs",
                    sid, exc, delay)
        raise
    retry.pop(sid, None)


async def retry_pending_stops(manager: SessionManager, *, budget: float | None = None) -> int:
    """Finish explicit stops reported unconfirmed; returns how many committed in ``budget``.

    Every due stop reaches its launch at once as an owned task (one per
    session) under the one pass ``budget``, so unreachable Hosts never hold up
    the heartbeat or the startup pass (``budget`` defaults to
    :data:`owned_passes.PASS_BUDGET_S`). A reach still running at the budget
    finishes in the background; a failed one backs off, and either way the
    ``pending_stop`` mark stays until a stop is confirmed.
    """
    index = manager._host_index
    if index is None:
        return 0
    retry: dict[str, tuple[int, float]] = manager.__dict__.setdefault("_pending_stop_retry", {})
    now = time.monotonic()
    due: dict[str, Any] = {}
    for rec in list(index.all()):
        sid = rec.session_id
        session = manager._sessions.get(sid)
        if (
            session is None or not is_pending(rec) or not still_due(session, rec)
            or session._lifecycle_lock.locked() or retry.get(sid, (0, 0.0))[1] > now
        ):
            continue
        due[sid] = functools.partial(_retry, manager, sid)
    outcomes = await owned_passes.run_pass(manager, _KEY, due, budget=budget)
    return sum(1 for outcome in outcomes.values() if not isinstance(outcome, BaseException))
