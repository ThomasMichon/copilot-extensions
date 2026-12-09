"""The messages an owner takes, and the errors its callers see.

Commands come from callers and carry a reply. Events come from the owner's own
effects and timers and carry none. Each message names its kind; its payload
stays opaque here. The step function that handles a message gives the payload
its meaning: while handlers are only serialized (step 1 of the migration), a
command's payload is the call to run; typed payloads come with the transition
table.
"""

from __future__ import annotations

import asyncio
import contextvars
import enum
from dataclasses import dataclass, field
from typing import Any


class CommandKind(enum.Enum):
    START = "start"
    SUBMIT = "submit"
    INTERRUPT = "interrupt"
    STOP = "stop"
    END = "end"
    END_IF_IDLE = "end_if_idle"
    RESYNC = "resync"
    RESUME = "resume"
    HANDOFF = "handoff"
    INSPECT = "inspect"
    DRAIN = "drain"
    SHUTDOWN = "shutdown"


class EventKind(enum.Enum):
    LAUNCH_SUCCEEDED = "launch_succeeded"
    LAUNCH_FAILED = "launch_failed"
    REATTACH_SUCCEEDED = "reattach_succeeded"
    REATTACH_UNREACHABLE = "reattach_unreachable"
    PROMPT_WRITTEN = "prompt_written"
    TURN_FINISHED = "turn_finished"
    CANCEL_WRITTEN = "cancel_written"
    CANCEL_SETTLED = "cancel_settled"
    HOST_EXITED = "host_exited"
    INSPECT_RESULT = "inspect_result"
    CLEANUP_CONFIRMED = "cleanup_confirmed"
    CLEANUP_UNCONFIRMED = "cleanup_unconfirmed"
    PERSIST_REFUSED = "persist_refused"
    TIMER_FIRED = "timer_fired"


SWEEPING = frozenset({CommandKind.STOP, CommandKind.END, CommandKind.SHUTDOWN})
"""Commands that end the session and so supersede the ones queued before them."""

SWEPT = frozenset({
    CommandKind.START, CommandKind.SUBMIT, CommandKind.RESYNC, CommandKind.RESUME,
    CommandKind.HANDOFF,
})
"""Commands a later sweeping command supersedes while queued or preemptible."""


@dataclass(frozen=True)
class Generations:
    """The launch and turn generations an effect started under."""

    launch_gen: int = 0
    turn_gen: int = 0


@dataclass(frozen=True)
class Command:
    """A caller's request.

    ``context`` is the caller's context, which the step runs in a copy of, so
    the step sees what the caller's own code would have seen inline (a held
    launch lock, hydration). ``origin`` is the task the caller acts for (see
    :func:`~agent_bridge.session_owner.context.acting_task`). Without a
    context the step runs in a fresh copy of the owner's own.
    """

    kind: CommandKind
    payload: Any = None
    context: contextvars.Context | None = field(default=None, compare=False, repr=False)
    origin: asyncio.Task[Any] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Event:
    kind: EventKind
    payload: Any = None
    gens: Generations | None = None


Message = Command | Event


class CommandRefused(Exception):
    """The owner refused a command without acting on it."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OwnerGone(RuntimeError):
    """The owner exited before it replied: "owner ended" or "owner failed".

    A command that was running when the owner exited may have been partly
    carried out; one that was still queued was not.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class InboxClosed(RuntimeError):
    """The owner has retired or exited; go through the registry for a fresh one."""


class SelfSendError(RuntimeError):
    """An owner's running step sent a command to itself, which could only deadlock."""


class DoubleSettleError(RuntimeError):
    """A reply was settled twice: an owner bug."""
