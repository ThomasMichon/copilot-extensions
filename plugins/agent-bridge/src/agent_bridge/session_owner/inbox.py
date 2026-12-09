"""Sequenced envelopes and the owner's FIFO inbox.

Every envelope gets a process-wide sequence number when it is enqueued. There
is one queue and no priority lane, so a command never overtakes one it
depends on: an Interrupt never overtakes the Submit it targets, and a Stop
never overtakes the Start it should cancel.

A command that ends the session (:data:`~.messages.SWEEPING`) sweeps the queue
when it is enqueued: every earlier Start, Submit, Resync, Resume or Handoff
still queued is marked superseded, and the owner refuses it with "stopping"
when it reaches it, without running anything. None of them had been answered, so this
is a valid order. Interrupt does not sweep.

A command's reply future settles exactly once. Until the owner dequeues the
command its caller can withdraw it, and the envelope is dropped unanswered --
except a command that ends the session, which acted when it swept.
"""

from __future__ import annotations

import asyncio
import enum
import itertools
from collections import deque
from typing import Any

from .messages import SWEEPING, SWEPT, Command, DoubleSettleError, InboxClosed, Message

_SEQUENCE = itertools.count(1)


class EnvelopeState(enum.Enum):
    QUEUED = "queued"
    DEQUEUED = "dequeued"
    WITHDRAWN = "withdrawn"
    DROPPED = "dropped"  # still queued when the owner exited


def _consume(reply: asyncio.Future[Any]) -> None:
    # A caller that withdrew, posted without waiting or was cancelled while
    # the owner finished its command never reads the outcome.
    if not reply.cancelled():
        reply.exception()


class Envelope:
    """One message in an owner's inbox, with its reply future if it is a command."""

    __slots__ = (
        "_settled", "enqueued_at", "message", "reply", "seq", "state", "superseded",
    )

    def __init__(
        self,
        seq: int,
        message: Message,
        reply: asyncio.Future[Any] | None,
        enqueued_at: float,
    ) -> None:
        self.seq = seq
        self.message = message
        self.reply = reply
        self.enqueued_at = enqueued_at
        self.state = EnvelopeState.QUEUED
        self.superseded = False
        self._settled = False
        if reply is not None:
            reply.add_done_callback(_consume)

    @property
    def settled(self) -> bool:
        return self._settled

    def settle(self, result: Any = None, *, error: BaseException | None = None) -> None:
        """Answer the command: ``result``, or ``error`` if given. Exactly once."""
        if self.reply is None:
            raise RuntimeError(f"envelope {self.seq} is an event and has no reply")
        if self._settled:
            raise DoubleSettleError(f"the reply to envelope {self.seq} was settled twice")
        self._settled = True
        if self.reply.done():
            return
        if error is None:
            self.reply.set_result(result)
        elif isinstance(error, asyncio.CancelledError):
            self.reply.cancel()
        else:
            self.reply.set_exception(error)

    def __repr__(self) -> str:
        return f"<Envelope {self.seq} {self.message.kind.value} {self.state.value}>"


class Inbox:
    """The FIFO of one owner. Only that owner takes envelopes from it."""

    def __init__(self) -> None:
        self._queue: deque[Envelope] = deque()
        self._closed: str | None = None
        self._wakeup: asyncio.Future[None] | None = None

    def __len__(self) -> int:
        return len(self._queue)

    @property
    def closed(self) -> str | None:
        """Why the inbox was closed, or ``None`` while it is open."""
        return self._closed

    def queued(self) -> tuple[Envelope, ...]:
        return tuple(self._queue)

    def put(
        self,
        message: Message,
        *,
        reply: asyncio.Future[Any] | None,
        now: float,
    ) -> Envelope:
        """Sequence ``message`` and append it, sweeping first if it ends the session."""
        if self._closed is not None:
            raise InboxClosed(self._closed)
        envelope = Envelope(next(_SEQUENCE), message, reply, now)
        if isinstance(message, Command) and message.kind in SWEEPING:
            for queued in self._queue:
                if isinstance(queued.message, Command) and queued.message.kind in SWEPT:
                    queued.superseded = True
        self._queue.append(envelope)
        self.poke()
        return envelope

    def pop(self) -> Envelope | None:
        """The oldest envelope, now dequeued, or ``None`` if the queue is empty."""
        if not self._queue:
            return None
        envelope = self._queue.popleft()
        envelope.state = EnvelopeState.DEQUEUED
        return envelope

    def withdraw(self, envelope: Envelope) -> bool:
        """Drop ``envelope`` unanswered if it is still queued; return whether it was.

        A command that ends the session already acted when it was enqueued --
        it swept the queue and may have preempted the running step -- so it is
        never withdrawn: it runs, as a dequeued command does.
        """
        if envelope.state is not EnvelopeState.QUEUED or self._closed is not None:
            return False
        if isinstance(envelope.message, Command) and envelope.message.kind in SWEEPING:
            return False
        self._queue.remove(envelope)
        envelope.state = EnvelopeState.WITHDRAWN
        envelope._settled = True
        if envelope.reply is not None:
            envelope.reply.cancel()
        self.poke()
        return True

    async def wait(self) -> None:
        """Wait until an envelope arrives, one is withdrawn, or the inbox is poked."""
        if self._queue or self._closed is not None:
            return
        if self._wakeup is not None:
            raise RuntimeError("only the owner waits on its inbox")
        self._wakeup = asyncio.get_running_loop().create_future()
        try:
            await self._wakeup
        finally:
            self._wakeup = None

    def poke(self) -> None:
        """Wake the owner, if it is waiting, to look at its state again."""
        if self._wakeup is not None and not self._wakeup.done():
            self._wakeup.set_result(None)

    def close(self, reason: str) -> list[Envelope]:
        """Refuse every later envelope; return the queued ones, now dropped."""
        if self._closed is None:
            self._closed = reason
        dropped = list(self._queue)
        self._queue.clear()
        for envelope in dropped:
            envelope.state = EnvelopeState.DROPPED
        self.poke()
        return dropped

    def oldest_unsettled(self) -> float | None:
        """When the oldest queued command still waiting for its reply was enqueued."""
        for envelope in self._queue:
            if envelope.reply is not None and not envelope.settled:
                return envelope.enqueued_at
        return None
