"""Stopping-state tracking and queued-resume coordination for legacy ``SessionManager``."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .session_status import SessionStatus

if TYPE_CHECKING:
    from .session_manager import Session, SessionManager

log = logging.getLogger("agent-bridge.queued-resume")

CAPABILITY = "state_gated_send_resume"

_EXPECTED_STOP_SEQ: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "agent_bridge_queued_resume_expected_stop_seq",
    default=None,
)


@dataclass
class _LegacyResumeIntent:
    """Mutable latest queued-resume intent so a newer Resume refreshes target_seq."""

    target_seq: int
    gen: int = 1
    permission_callback: Any | None = None
    drain: bool = True
    allow_recreate: bool = False


def require_queued_resume_stop_seq(session: Any) -> None:
    """Reject a queued resume inside the lifecycle lock if a newer stop arrived."""
    expected = _EXPECTED_STOP_SEQ.get()
    if expected is not None and int(getattr(session, "_stop_seq", 0)) != expected:
        from .turn_admission import TeardownRacedError

        raise TeardownRacedError(
            f"Session {getattr(session, 'session_id', '')} received a newer stop before resume"
        )


def record_launch_refused(session: Any, exc: Any) -> None:
    """Record a host launch-policy refusal of a respawn and the durable stop it causes."""
    if session.event_log:
        session.event_log.append("launch_refused", {"codespace": exc.codespace, "reason": exc.reason})
        session.event_log.append("session_state_changed", {
            "status": SessionStatus.STOPPED.value, "reason": "launch_refused",
        })


def is_session_stopping(session: Any) -> bool:
    """Return True while an explicit stop teardown is actively in flight for ``session``."""
    return bool(
        getattr(session, "status", None) == SessionStatus.STOPPING
        or getattr(session, "_stop_settling", False)
        or getattr(session, "_stopping_count", 0) > 0
    )


def is_resume_queued(session: Any) -> bool:
    """Return True when ``session`` carries a queued-resume marker for HTTP 202 responses."""
    return bool(getattr(session, "resume_queued", False))


@contextlib.contextmanager
def stopping_scope(session: Any) -> Iterator[None]:
    """Track an active stop on a legacy ``Session`` and signal waiters when it finishes."""
    count = int(getattr(session, "_stopping_count", 0)) + 1
    session._stopping_count = count
    session._stop_seq = int(getattr(session, "_stop_seq", 0)) + 1
    ev: asyncio.Event | None = getattr(session, "_stop_settled_event", None)
    if ev is None:
        ev = asyncio.Event()
        session._stop_settled_event = ev
    ev.clear()
    try:
        yield
    finally:
        rem = max(0, int(getattr(session, "_stopping_count", 1)) - 1)
        session._stopping_count = rem
        if rem == 0:
            ev.set()


async def wait_stop_settled(session: Any) -> None:
    """Await completion of any in-flight stop on ``session``."""
    while is_session_stopping(session):
        ev: asyncio.Event | None = getattr(session, "_stop_settled_event", None)
        if ev is not None and not ev.is_set():
            await ev.wait()
        else:
            await asyncio.sleep(0.01)


def _queued_map(manager: Any) -> dict[str, asyncio.Task[Any]]:
    tasks = getattr(manager, "_queued_resumes", None)
    if not isinstance(tasks, dict):
        tasks = {}
        setattr(manager, "_queued_resumes", tasks)
    return tasks


def _intent_map(manager: Any) -> dict[str, _LegacyResumeIntent]:
    intents = getattr(manager, "_queued_resume_intents", None)
    if not isinstance(intents, dict):
        intents = {}
        setattr(manager, "_queued_resume_intents", intents)
    return intents


def has_queued_resume(manager: SessionManager, session_id: str) -> bool:
    task = _queued_map(manager).get(session_id)
    return task is not None and not task.done()


def cancel_queued_resume(manager: SessionManager, session_id: str) -> None:
    _intent_map(manager).pop(session_id, None)
    task = _queued_map(manager).pop(session_id, None)
    if task is not None and not task.done():
        task.cancel()


async def cancel_all_queued_resumes(manager: Any) -> None:
    """Cancel and await every queued-resume task owned by ``manager`` (and wrapped legacy)."""
    targets = [manager]
    legacy = getattr(manager, "_legacy", None)
    if legacy is not None and legacy is not manager:
        targets.append(legacy)
    pending: list[asyncio.Task[Any]] = []
    for target in targets:
        intents = getattr(target, "_queued_resume_intents", None)
        if isinstance(intents, dict):
            intents.clear()
        tasks = getattr(target, "_queued_resumes", None)
        if isinstance(tasks, dict):
            for task in list(tasks.values()):
                if not task.done():
                    task.cancel()
                pending.append(task)
            tasks.clear()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def queue_resume_after_stop(
    manager: SessionManager,
    session: Session,
    *,
    permission_callback: Any | None = None,
    drain: bool = True,
    allow_recreate: bool = False,
) -> Session:
    """Queue (or coalesce) a resume to run as soon as ``session``'s active stop finishes."""
    sid = session.session_id
    tasks = _queued_map(manager)
    intents = _intent_map(manager)
    target_seq = int(getattr(session, "_stop_seq", 0))
    intent = intents.get(sid)
    if intent is None:
        intent = _LegacyResumeIntent(
            target_seq=target_seq,
            gen=1,
            permission_callback=permission_callback,
            drain=drain,
            allow_recreate=allow_recreate,
        )
        intents[sid] = intent
    else:
        intent.target_seq = target_seq
        intent.gen += 1
        if permission_callback is not None:
            intent.permission_callback = permission_callback
        intent.drain = intent.drain or drain
        intent.allow_recreate = intent.allow_recreate or allow_recreate
    existing = tasks.get(sid)
    if existing is None or existing.done():

        async def _run(active_intent: _LegacyResumeIntent) -> None:
            current = asyncio.current_task()
            try:
                while True:
                    await wait_stop_settled(session)
                    if manager.is_draining:
                        return
                    if manager._sessions.get(sid) is not session:
                        return
                    seen_gen = active_intent.gen
                    seen_stop_seq = active_intent.target_seq
                    if int(getattr(session, "_stop_seq", 0)) != seen_stop_seq:
                        if active_intent.gen != seen_gen:
                            continue
                        return
                    if session.status != SessionStatus.STOPPED:
                        if active_intent.gen != seen_gen:
                            continue
                        return
                    tok = _EXPECTED_STOP_SEQ.set(seen_stop_seq)
                    try:
                        await manager.resume_session(
                            sid,
                            active_intent.permission_callback,
                            drain=active_intent.drain,
                            allow_recreate=active_intent.allow_recreate,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        log.warning("Queued resume after stop failed for %s: %s", sid, exc)
                    finally:
                        _EXPECTED_STOP_SEQ.reset(tok)
                    if active_intent.gen != seen_gen:
                        continue
                    return
            finally:
                if tasks.get(sid) is current:
                    tasks.pop(sid, None)
                if intents.get(sid) is active_intent:
                    intents.pop(sid, None)
                if getattr(session, "resume_queued", False) and not has_queued_resume(manager, sid):
                    setattr(session, "resume_queued", False)

        task = asyncio.create_task(_run(intent))
        tasks[sid] = task
    setattr(session, "resume_queued", True)
    return session


async def reconnect_disconnected_idle_client(
    manager: SessionManager,
    session: Session,
    *,
    epoch: int,
) -> None:
    """Reconnect a disconnected client on an already-STARTED (IDLE) legacy session."""
    from .adopted_turn import AdoptedTurnBusyError
    from .hosting_policy import require_session_hosting
    from .session_state import publish
    from .turn_admission import TeardownRacedError, require_admissible, resume_epoch

    session_id = session.session_id
    await require_session_hosting(manager, session, operation="implicit resume")
    require_admissible(session, epoch)
    if not manager._client_running(session):
        prior = (session.status, session.client)
        publish(session, status=SessionStatus.STOPPED)
        with resume_epoch(session, epoch):
            try:
                await manager.resume_session(
                    session_id,
                    drain=False,
                    allow_recreate=session.target.type != "remote-acp",
                )
            except TeardownRacedError:
                row = manager._db.get_session(session_id) or {"status": "stopped"}
                if (
                    session.status is SessionStatus.STOPPED
                    and session.client is prior[1]
                    and row["status"] != SessionStatus.STOPPED.value
                ):
                    publish(session, status=prior[0])
                raise
            except ValueError:
                attached = manager._client_running(session)
                if session.status != SessionStatus.IDLE or not attached:
                    raise
        require_admissible(session, epoch)
    if await manager._hosted_turn_live(session):
        raise AdoptedTurnBusyError(f"Session {session_id} is running, not idle")
    require_admissible(session, epoch)


def maybe_queue_resume_after_stop(
    manager: SessionManager,
    session: Session,
    *,
    permission_callback: Any | None = None,
    drain: bool = True,
    allow_recreate: bool = False,
    owner_native_resume: bool = False,
    acquisition_launch: Any | None = None,
    recovery_operation: Any | None = None,
) -> Session | None:
    """Queue a resume if ``session`` is actively stopping on an ordinary resume call."""
    require_queued_resume_stop_seq(session)
    if (
        is_session_stopping(session)
        and recovery_operation is None
        and acquisition_launch is None
        and not owner_native_resume
    ):
        if manager.is_draining:
            from .session_manager import DaemonDrainingError

            raise DaemonDrainingError("session")
        return queue_resume_after_stop(
            manager,
            session,
            permission_callback=permission_callback,
            drain=drain,
            allow_recreate=allow_recreate,
        )
    return None
