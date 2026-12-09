"""Which owner step, if any, the running code belongs to.

Each owner step runs in its own task, whose context carries a mark naming the
owner and the step's sequence number. Child tasks the step creates inherit the
mark, including the one Python 3.11 creates inside ``asyncio.wait_for``. The
owner reads it to refuse a command its running step sends to itself, which
could only deadlock, and to admit that step's session-state writes.
``session_launch_lock.detached_context`` clears it, so an effect or a
background task started through it is not part of the step.
"""

from __future__ import annotations

import contextvars

StepMark = tuple[object, int]
"""An owner's identity token and the sequence number of one of its steps."""

_STEP: contextvars.ContextVar[StepMark | None] = contextvars.ContextVar(
    "agent_bridge_owner_step", default=None,
)


def current_step() -> StepMark | None:
    """The mark of the owner step the running code belongs to, if any."""
    return _STEP.get()


def mark_step(owner_token: object, seq: int) -> None:
    """Mark the current context as step ``seq`` of the owner ``owner_token``.

    Run it with ``Context.run`` on the context the step's task will use.
    """
    _STEP.set((owner_token, seq))


def clear_step() -> None:
    """Unmark the current context. Run it with ``Context.run`` on a copy."""
    _STEP.set(None)
