"""The owner registry: at most one live owner per session.

Owners are lazy. :meth:`OwnerRegistry.get_or_create` is a synchronous
dictionary operation on the loop, so two callers can never create two owners
for one session. An owner that retires or exits leaves the registry -- only if
its entry is still that owner -- and the next command creates a fresh one.
An owner that exited while a step ran leaves only once that cancelled step has
finished its cleanup; until then the session's commands and events are refused
with the owner's exit reason (:class:`~.messages.OwnerGone`), so no
replacement runs beside the cleanup.

A caller sends a command with :meth:`OwnerRegistry.call` and awaits its reply.
Cancelled while the command is still queued, the caller withdraws it. Once the
owner has taken it, the caller's cancellation no longer reaches it by default
(the reply is awaited under ``asyncio.shield``) and the owner finishes the
step; with ``forward_cancel`` it cancels the running step instead and waits
for it to settle, as it would have had it run the operation itself.
:meth:`OwnerRegistry.post` queues a message without waiting for a reply.

Orderly shutdown sends Shutdown to every owner, then joins them all within one
bound. It never cancels an owner; one still running at the bound is returned
to the caller, and the durable intent it wrote lets the next process recover
it.

The registry belongs to one event loop: the first one that uses it. It is not
thread-safe; only :meth:`OwnerRegistry.peek` may run elsewhere.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from .inbox import Envelope
from .messages import Command, CommandKind, CommandRefused, InboxClosed, Message, OwnerGone
from .owner import SHUTTING_DOWN, SessionOwner, _cancelling

OwnerFactory = Callable[[str], SessionOwner]
"""Builds the (unstarted) owner for a session id."""


class OwnerRegistry:
    def __init__(self, factory: OwnerFactory) -> None:
        self._factory = factory
        self._owners: dict[str, SessionOwner] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closing = False

    def __len__(self) -> int:
        return len(self._owners)

    @property
    def closing(self) -> bool:
        return self._closing

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        """The event loop the registry is bound to, once one has used it."""
        return self._loop

    def _check_loop(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif loop is not self._loop:
            raise RuntimeError("the session owner registry is bound to another event loop")

    def peek(self, session_id: str) -> SessionOwner | None:
        """The session's owner, from any thread; for checks, never for sending."""
        return self._owners.get(session_id)

    def get(self, session_id: str) -> SessionOwner | None:
        self._check_loop()
        owner = self._owners.get(session_id)
        return owner if owner is not None and owner.exited is None else None

    def get_or_create(self, session_id: str) -> SessionOwner:
        """The session's live owner, started now if it has none."""
        owner = self.get(session_id)
        if owner is not None:
            return owner
        stale = self._owners.get(session_id)
        if stale is not None and stale.exited is not None and stale.lingering_step is not None:
            raise OwnerGone(stale.exited)
        if self._closing:
            raise CommandRefused(SHUTTING_DOWN)
        owner = self._factory(session_id)
        if owner.session_id != session_id:
            raise ValueError(f"factory built an owner for {owner.session_id}, not {session_id}")
        self._owners[session_id] = owner
        owner.start(on_exit=self._forget)
        return owner

    def _forget(self, owner: SessionOwner) -> None:
        if self._owners.get(owner.session_id) is owner:
            del self._owners[owner.session_id]

    def _enqueue(self, session_id: str, message: Message) -> tuple[SessionOwner, Envelope]:
        owner = self.get_or_create(session_id)
        try:
            return owner, owner.enqueue(message)
        except InboxClosed:
            # The owner retired between lookup and enqueue: fail over once.
            self._forget(owner)
            owner = self.get_or_create(session_id)
            return owner, owner.enqueue(message)

    def post(self, session_id: str, message: Message) -> Envelope:
        """Queue ``message`` on the session's owner without waiting for a reply."""
        return self._enqueue(session_id, message)[1]

    async def call(
        self, session_id: str, command: Command, *, forward_cancel: bool = False,
    ) -> Any:
        """Send ``command`` to the session's owner and return its reply.

        With ``forward_cancel``, a caller cancelled once its command is running
        cancels the step and waits for it to settle, as if it had run the
        operation itself: the step's cleanup finishes before the caller sees
        ``CancelledError``, or the step's own outcome if it absorbed the
        cancellation.
        """
        if not isinstance(command, Command):
            raise TypeError("call() takes a command; post() an event")
        owner, envelope = self._enqueue(session_id, command)
        reply = envelope.reply
        assert reply is not None
        step: asyncio.Task[Any] | None = None
        while True:
            try:
                result = await asyncio.shield(reply)
                break
            except asyncio.CancelledError:
                if step is not None:
                    if reply.done():
                        await _join(step)
                        raise _cancellation(step)
                    continue  # cancelled again while the cancelled step settles
                if reply.done():
                    if forward_cancel:
                        # An exited owner failed the reply; its step may still clean up.
                        await _join(owner.lingering_for(envelope))
                    raise
                if owner.withdraw(envelope) or not forward_cancel:
                    raise
                step = owner.cancel_running(envelope)
                if step is None:
                    raise
            except CommandRefused:
                if step is not None:
                    raise asyncio.CancelledError() from None
                raise
            except OwnerGone:
                if step is None:
                    # An uncancelled caller hears the owner's failure at once; the
                    # registry refuses the session until the step's cleanup ends.
                    raise
                # The owner exited while the cancelled step cleaned up and failed
                # its reply early, so the cancelled caller waits for that cleanup.
                await _join(step)
                raise _cancellation(step)
        if step is not None and _cancelling(step) == 0:
            # The step absorbed the cancellation and uncancelled itself; run by
            # the caller, that would have uncancelled the caller.
            uncancel: Callable[[], int] | None = getattr(asyncio.current_task(), "uncancel", None)
            if uncancel is not None:
                uncancel()
        return result

    async def shutdown(self, timeout: float) -> list[SessionOwner]:
        """Shut every owner down; return those still running after ``timeout`` seconds.

        An exited owner whose cancelled step is still cleaning up counts as running.

        From then on the registry creates no owner.
        """
        self._check_loop()
        self._closing = True
        owners = [owner for owner in self._owners.values() if owner.exited is None]
        # An exited owner's cancelled step may still be cleaning up; it is joined too.
        tracked = owners + [
            owner for owner in self._owners.values()
            if owner.exited is not None and owner.lingering_step is not None
        ]
        for owner in owners:
            try:
                owner.enqueue(Command(CommandKind.SHUTDOWN))
            except InboxClosed:
                pass
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        # Rechecked after every completion: an owner that fails or is cancelled during
        # the wait leaves a cancelled step cleaning up, which must be joined as well.
        while pending := _unfinished(tracked):
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.wait(pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        return [owner for owner in tracked if _unfinished([owner])]


def _unfinished(owners: list[SessionOwner]) -> set[asyncio.Task[Any]]:
    """The owner tasks and cancelled-step cleanups of ``owners`` still running."""
    tasks: set[asyncio.Task[Any]] = set()
    for owner in owners:
        if owner.task is not None and not owner.task.done():
            tasks.add(owner.task)
        if (step := owner.lingering_step) is not None:
            tasks.add(step)
    return tasks


def _cancellation(step: asyncio.Task[Any]) -> asyncio.CancelledError:
    """The ``CancelledError`` that ended ``step``, keeping the cause its cleanup chained."""
    if step.cancelled():
        try:
            step.result()
        except asyncio.CancelledError as error:
            return error
    return asyncio.CancelledError()


async def _join(task: asyncio.Task[Any] | None) -> None:
    """Wait for ``task``, if any, to finish, through any cancellation of the waiter."""
    while task is not None and not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            continue
