"""Durably queue one prompt, and queue one a Stop or End refused.

:meth:`~agent_bridge.session_prompts._SessionPromptMixin.submit_or_queue_prompt`
admits a prompt as one Submit step of the session's owner. A Stop or End that
supersedes or preempts that step refuses it before its prompt was sent or
queued (every preemptible wait comes before either), which would turn the
prompt into an error where admission racing a stop used to queue it; a
prompt submitted while a Stop runs would instead resume the session the
Stop stopped. :func:`queue_behind_stop` restores the queued outcome for both
as its own step, after the Stop: it queues the prompt and lets the heartbeat deliver it, and never
resumes the session the Stop stopped.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, cast

from .session_routing import CommandKind, OperationStopped, routed
from .turn_admission import defer_kick

if TYPE_CHECKING:
    from .session_manager import Session, SessionManager

log = logging.getLogger(__name__)


def note_stop_notice(session: Session) -> None:
    """Record a stop's wind-down notice: it must not leave a successor behind."""
    session._stop_requested, session._handoff_pending = True, False
    session._stop_notices += 1


def enqueue_row(
    manager: SessionManager, session: Session, prompt: str, caller_id: str | None,
) -> dict[str, Any]:
    """Persist ``prompt`` at the back of the session's queue; return the queued outcome."""
    session_id = session.session_id
    queue_id = manager._db.enqueue_prompt(session_id, prompt, time.time(), caller_id=caller_id)
    position = manager._db.count_pending_prompts(session_id)
    if session.event_log:
        session.event_log.append("prompt_enqueued", {
            "queue_id": queue_id,
            "caller_id": caller_id,
            "position": position,
        })
    log.info(
        "Queued prompt %d for session %s (position %d, status=%s)",
        queue_id, session_id, position, session.status.value,
    )
    return {
        "queued": True,
        "queue_id": queue_id,
        "position": position,
        "status": session.status.value,
    }


@routed(CommandKind.SUBMIT)
async def queue_behind_stop(
    manager: Any, session_id: str, prompt: str, *,
    caller_id: str | None = None, no_resume: bool = False,
) -> dict[str, Any]:
    """Queue a prompt behind a Stop or End, without a kick or resume.

    For a prompt submitted while the Stop or End was running or queued, or
    whose admission it refused.

    Refused again (a further Stop or End), it fails; once the session is gone,
    it fails with ``KeyError``.
    """
    from .managed_stop_state import prompt_fenced

    manager = cast("SessionManager", manager)
    session_id = manager._resolve_ref(session_id) or session_id
    session = manager._sessions.get(session_id)
    if not session:
        raise KeyError(f"Session {session_id} not found")
    async with session._turn_start_lock:
        if manager._sessions.get(session_id) is not session:
            raise KeyError(f"Session {session_id} not found")
        if prompt_fenced(manager, session_id):
            raise ValueError("exact_stop_requires_resume: Exact stop requires explicit resume")
        if no_resume:
            note_stop_notice(session)
        result = enqueue_row(manager, session, prompt, caller_id)
        defer_kick(session)  # the heartbeat kicks it; a stopped session stays stopped
        return result


async def admit_or_queue_behind_stop(
    manager: SessionManager, session_id: str, prompt: str, *,
    caller_id: str | None, no_resume: bool,
) -> tuple[dict[str, Any], Session | None, int]:
    """Admit a prompt as one Submit step, or queue it behind a Stop or End.

    Returns the outcome, the session whose queue the caller kicks after the
    step (None when the prompt was queued behind a Stop), and the epoch the
    admission decided under.
    """
    owner = manager._owners().peek(manager._resolve_ref(session_id) or session_id)
    if owner is None or not owner.ending():
        try:
            return await manager._admit_or_queue_prompt(
                session_id, prompt, caller_id=caller_id, no_resume=no_resume,
            )
        except OperationStopped:
            pass
    result = await queue_behind_stop(
        manager, session_id, prompt, caller_id=caller_id, no_resume=no_resume,
    )
    return result, None, 0
