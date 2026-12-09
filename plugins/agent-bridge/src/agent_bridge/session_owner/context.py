"""Which owner steps, if any, the running code belongs to, and for whom it acts.

Each owner step runs in its own task, whose context carries a chain of marks,
each naming an owner and one of its step's sequence numbers. A step started
for a command copies its caller's context, so the chain grows by one mark per
owner a call passes through: the step of session B that session A's step is
waiting on carries both A's mark and B's. Child tasks a step creates inherit
the chain, including the one Python 3.11 creates inside ``asyncio.wait_for``.
An owner reads the chain to refuse a command that one of the steps it is
waiting on sends back to it, which could only deadlock, and to admit those
steps' session-state writes. ``session_launch_lock.detached_context`` clears
the chain, so an effect or a background task started through it is not part
of any step.

An effect's context carries its owner instead (:func:`mark_effect`), and the
tasks an effect creates inherit it, so the owner can admit their writes too.

A step also records the task it runs for: the caller whose command it carries
out. :func:`acting_task` returns that caller inside the step's own task, so a
guard the caller bound to its task before the call still recognizes the step
as the same operation.
"""

from __future__ import annotations

import asyncio
import contextvars

StepMark = tuple[object, int]
"""An owner's identity token and the sequence number of one of its steps."""

_STEP: contextvars.ContextVar[tuple[StepMark, ...]] = contextvars.ContextVar(
    "agent_bridge_owner_step", default=(),
)
_EFFECT: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "agent_bridge_owner_effect", default=None,
)
_ACTING: contextvars.ContextVar[tuple[asyncio.Task[object], asyncio.Task[object]] | None] = (
    contextvars.ContextVar("agent_bridge_owner_acting_task", default=None)
)


def current_step() -> StepMark | None:
    """The mark of the innermost owner step the running code belongs to, if any."""
    chain = _STEP.get()
    return chain[-1] if chain else None


def in_chain(owner_token: object, seq: int) -> bool:
    """Whether the running code belongs to step ``seq`` of ``owner_token``, or waits for it."""
    return any(owner is owner_token and step == seq for owner, step in _STEP.get())


def mark_step(owner_token: object, seq: int) -> None:
    """Add step ``seq`` of the owner ``owner_token`` to the current context's chain.

    Run it with ``Context.run`` on the context the step's task will use.
    """
    _STEP.set((*_STEP.get(), (owner_token, seq)))


def clear_step() -> None:
    """Unmark the current context. Run it with ``Context.run`` on a copy."""
    _STEP.set(())
    _EFFECT.set(None)
    _ACTING.set(None)


def mark_effect(owner_token: object) -> None:
    """Mark the current context as an effect of ``owner_token``. Run it on a copy."""
    _EFFECT.set(owner_token)


def effect_owner() -> object | None:
    """The owner whose effect the running code belongs to, if any."""
    return _EFFECT.get()


def act_for(origin: asyncio.Task[object] | None) -> None:
    """Record, in the running step's own task, the caller task it runs for."""
    task = asyncio.current_task()
    if task is not None and origin is not None:
        _ACTING.set((task, origin))


def acting_task() -> asyncio.Task[object] | None:
    """The task the running code acts for.

    Inside a step's own task, that is the caller whose command the step runs
    (transitively, when that caller was itself a step); anywhere else, the
    current task. Raises ``RuntimeError`` outside a running event loop, like
    ``asyncio.current_task``.
    """
    current = asyncio.current_task()
    acting = _ACTING.get()
    if acting is not None and current is acting[0]:
        return acting[1]
    return current
