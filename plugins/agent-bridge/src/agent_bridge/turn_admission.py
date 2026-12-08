"""One serialization point between turn admission and session teardown.

Turn admission holds only a session's turn-start lock, while a non-exact
stop, an end and a resync hold only its lifecycle lock. Each teardown enters
:class:`teardown_fence` before its first await, which advances the session's
teardown epoch. A turn interrupt (and an ACP cancel) is fenced the same way
until its cancel is written; an adopted Host turn's interrupt from before it
asks the Host whether a turn is live. Admission captures the epoch on entry and calls
:func:`require_admissible` after every await; its last check runs with no
await before the turn is committed. A turn is therefore never committed once
a teardown has started, and a teardown that starts after the commit finds the
turn running with its prompt task, which it cancels before detaching.
A resume decided under an epoch (an implicit resume, a queued prompt's kick,
or a heartbeat recovery of a Host that died) is pinned to it with
:func:`resume_epoch`, and resume re-checks the pin under the lifecycle lock,
so it never relaunches a session that a stop ended while the resume waited.

A committed turn's prompt task still has awaits before its prompt reaches the
agent. Its :class:`SendGate` is checked with no await before the prompt is
enqueued (:func:`check_send_boundary`): a stop that advanced the epoch, or an
interrupt that closed the gate (:func:`drop_unsent_turn`), before that point
drops the prompt unsent, so the cancel that follows never precedes it.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any

_resume_pin: ContextVar[tuple[str, int, object] | None] = ContextVar("resume_pin", default=None)
_send_gate: ContextVar[SendGate | None] = ContextVar("send_gate", default=None)


class TeardownRacedError(ValueError):
    """A stop, end or resync started while this prompt was being admitted.

    A ``ValueError``, so the turns route answers 409 as for any session that
    is stopping; queued admission catches it and keeps the prompt queued.
    """


class PromptSendDropped(TeardownRacedError):
    """A stop or interrupt reached this turn before its prompt was sent."""


class SendGate:
    """The final check between a committed turn and its prompt leaving the bridge."""

    def __init__(self, session: Any, epoch: int) -> None:
        self.session = session
        self.epoch = epoch
        self.closed = False
        self.spent = False

    def check(self) -> None:
        """Spend the gate on the turn's prompt: pass it, or raise :class:`PromptSendDropped`."""
        self.spent = True
        if self.closed or admission_epoch(self.session) != self.epoch:
            self.closed = True
            raise PromptSendDropped(
                f"Session {self.session.session_id} turn was stopped before its prompt was sent"
            )


class teardown_fence:
    """Mark a session as being torn down for the duration of the block.

    Usable with ``with`` or ``async with``. Entering advances the teardown
    epoch, so an admission that began earlier fails its next check.
    """

    def __init__(self, session: Any) -> None:
        self._session = session

    def __enter__(self) -> teardown_fence:
        session = self._session
        session._teardown_epoch = getattr(session, "_teardown_epoch", 0) + 1
        session._teardowns = getattr(session, "_teardowns", 0) + 1
        return self

    def __exit__(self, *exc: object) -> None:
        self._session._teardowns -= 1

    async def __aenter__(self) -> teardown_fence:
        return self.__enter__()

    async def __aexit__(self, *exc: object) -> None:
        self.__exit__(*exc)


def admission_epoch(session: Any) -> int:
    """The teardown epoch an admission captures on entry."""
    return int(getattr(session, "_teardown_epoch", 0))


def teardown_active(session: Any) -> bool:
    """Whether a stop is settling or a stop, end or resync is under way."""
    return bool(getattr(session, "_stop_settling", False)) or getattr(session, "_teardowns", 0) > 0


def admissible(session: Any, epoch: int) -> bool:
    """Whether no teardown has started since ``epoch`` was captured."""
    return not teardown_active(session) and admission_epoch(session) == epoch


def require_admissible(session: Any, epoch: int) -> None:
    """Raise :class:`TeardownRacedError` if a teardown started since ``epoch``."""
    if not admissible(session, epoch):
        raise TeardownRacedError(f"Session {session.session_id} is stopping, not idle")


@contextlib.contextmanager
def resume_epoch(session: Any, epoch: int) -> Iterator[None]:
    """Pin resumes of ``session`` this task awaits in the block to ``epoch``.

    The pin binds the current task only: a task created in the block copies
    the context, but its resumes are not pinned.
    """
    token = _resume_pin.set((session.session_id, epoch, asyncio.current_task()))
    try:
        yield
    finally:
        _resume_pin.reset(token)


def require_resume_epoch(session: Any) -> None:
    """Refuse a pinned resume once a teardown started after its decision.

    Called by resume with the lifecycle lock held, before its first effect.
    """
    pin = _resume_pin.get()
    if pin is not None and pin[0] == session.session_id and pin[2] is asyncio.current_task():
        require_admissible(session, pin[1])


def defer_kick(session: Any) -> None:
    """Have the heartbeat deliver the queue once the current teardown ends.

    A prompt queued (or left queued) because a teardown raced its admission
    has no turn settle left to drain it; a session the teardown stopped
    stays stopped, since the kick never resumes.
    """
    session._kick_after_teardown = True


def take_deferred_kick(session: Any) -> bool:
    """Consume a kick :func:`defer_kick` recorded."""
    deferred = bool(getattr(session, "_kick_after_teardown", False))
    session._kick_after_teardown = False
    return deferred


@contextlib.contextmanager
def send_gate(session: Any, epoch: int) -> Iterator[SendGate]:
    """Give the prompt task created in the block a gate bound to ``epoch``.

    The task copies the context, so its send checks this turn's gate; the
    session keeps it for :func:`drop_unsent_turn`.
    """
    gate = SendGate(session, epoch)
    session._send_gate = gate
    token = _send_gate.set(gate)
    try:
        yield gate
    finally:
        _send_gate.reset(token)


def drop_unsent_turn(session: Any) -> None:
    """Close the current turn's gate, so a prompt not yet sent never is."""
    gate = getattr(session, "_send_gate", None)
    if gate is not None:
        gate.closed = True


def check_send_boundary() -> None:
    """Check the current task's gate immediately before its prompt is enqueued.

    The gate covers the turn's own prompt, the first send in the task's
    context, whether that send passes or is dropped. A send with no gate (a
    test sending directly), or a later send in the same context (a handoff
    brief the settled turn scheduled, even after its prompt was dropped), is
    unaffected.
    """
    gate = _send_gate.get()
    if gate is not None and not gate.spent:
        gate.check()
