"""The owner task: one session's commands and events, one step at a time.

The owner takes envelopes from its inbox in sequence order and runs each as a
**step**: the pluggable ``step`` function, in a task of its own whose context
marks it as that step (:mod:`.context`). A command's step runs in a copy of
the context its caller sent, so it sees what the caller's code would have seen
had it run the operation itself; an event's step runs in a copy of the
owner's. The owner awaits the step before it takes the next envelope, so no
two steps of one session interleave. A step that needs another operation on
its own session calls that operation's body directly; a command sent to an
owner by its running step, or by any step that step is waiting on, fails
loudly with :class:`~.messages.SelfSendError`, since it could only deadlock.

Replies. A command's step result, or its exception, settles its reply. A
command a sweep superseded (:mod:`.inbox`) is refused with "stopping" and no
step runs. An event has no reply, and an event step that raises fails the
owner: the owner has lost an outcome, so it can no longer trust its state. So
does an effect outcome that cannot become an event, at once, even while a step
runs; that step is cancelled.

Preemption. A sweeping command enqueued while a Start, Submit, Resync,
Resume or Handoff step runs cancels that step if it is inside a
:meth:`preemptible` region, the parts of a handler whose cancellation cleanup
is safe; otherwise the step's next region refuses to start. Either way its caller gets
"stopping", also when a cancelled step absorbs the cancellation and returns.
A step is cancelled at most once, whether by preemption or by its caller
(:meth:`cancel_running`). Interrupt never preempts. Handler code that may run
inside or outside a step enters the region through :func:`step_preemptible`.

Exit. An owner at rest -- no running step, an empty inbox, no effects, and a
session the ``at_rest`` predicate calls settled -- retires: it closes its
inbox and leaves the registry. After a Shutdown step it refuses every later
command and exits once its effects have finished. Whenever it exits, every
command still queued, and a running step's unsettled reply, fail with
:class:`~.messages.OwnerGone` ("owner ended", or "owner failed" when the owner
raised, in which case ``on_failure`` is told first). Its effects keep running.
A step still running at exit is cancelled, unless a preemption already did,
and ``on_exit`` (which takes the owner out of its registry) waits until that
step has finished its cleanup. A step is never cancelled twice.

The owner task runs in an empty context: it inherits nothing from whichever
caller created it -- no launch-lock hold, no step mark, no hydration
exemption.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import dataclass
from typing import Any

from .context import act_for, current_step, effect_owner, in_chain, mark_step
from .effects import EffectRegistry, ToEvent, no_event
from .inbox import Envelope, Inbox
from .messages import (
    SWEEPING, SWEPT, Command, CommandKind, CommandRefused, Event, Generations, Message,
    OwnerGone, SelfSendError,
)

logger = logging.getLogger(__name__)

Step = Callable[["SessionOwner", Message], Coroutine[Any, Any, Any]]
"""Runs one message for its owner; a command's result is its reply."""

OWNER_ENDED = "owner ended"
OWNER_FAILED = "owner failed"
STOPPING = "stopping"
SHUTTING_DOWN = "shutting down"


@dataclass(frozen=True)
class OwnerSnapshot:
    """What an owner is doing, for inspection and stuck-owner signals."""

    session_id: str
    state: str
    inbox_depth: int
    effects: tuple[tuple[str, Generations, float], ...]
    step: tuple[str, int, float] | None
    """The running step's message kind, sequence number and age."""
    last_step_latency: float | None
    oldest_reply_age: float | None
    """How long the oldest command, running or queued, has waited for its reply."""
    exited: str | None


@dataclass
class _Running:
    envelope: Envelope
    task: asyncio.Task[Any]
    started_at: float
    regions: int = 0
    sweep_pending: bool = False
    preempted: bool = False
    cancelled: bool = False

    def cancel(self, msg: str | None = None) -> bool:
        """Cancel the step at most once; whether this call took its one cancellation.

        A second cancellation would interrupt the cleanup the first one started.
        That includes a cancellation already underway in the step's own task, such
        as its ``asyncio.timeout()`` or ``deadline_scope()`` expiring: it counts as
        the step's one cancellation, and no other is issued.
        """
        if self.cancelled or self.task.done():
            return False
        self.cancelled = True
        if not _cancelling(self.task):
            self.task.cancel(msg)
        return True

    @property
    def sweepable(self) -> bool:
        message = self.envelope.message
        return isinstance(message, Command) and message.kind in SWEPT


def _cancelling(task: asyncio.Task[Any]) -> int:
    """The cancellation requests pending on ``task`` (``Task.cancelling()``, 3.11+)."""
    cancelling: Callable[[], int] | None = getattr(task, "cancelling", None)
    return 0 if cancelling is None else cancelling()


def _retrieve(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        task.exception()


def _always() -> bool:
    return True


def _undescribed() -> str:
    return ""


class SessionOwner:
    """The one task that runs every operation on one session."""

    def __init__(
        self,
        session_id: str,
        *,
        step: Step,
        at_rest: Callable[[], bool] = _always,
        describe: Callable[[], str] = _undescribed,
        on_failure: Callable[[SessionOwner, BaseException], None] | None = None,
    ) -> None:
        self.session_id = session_id
        self._step = step
        self._at_rest = at_rest
        self._describe = describe
        self._on_failure = on_failure
        self._on_exit: Callable[[SessionOwner], None] | None = None
        self._inbox = Inbox()
        self._effects = EffectRegistry(
            self._post_event, self._record_crash, self._inbox.poke, label=session_id,
            token=self,
        )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._running: _Running | None = None
        self._lingering: _Running | None = None
        self._crash: BaseException | None = None
        self._crashed: asyncio.Future[None] | None = None
        self._shutdown = False
        self._exited: str | None = None
        self._last_latency: float | None = None

    @property
    def task(self) -> asyncio.Task[None] | None:
        return self._task

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._loop

    @property
    def exited(self) -> str | None:
        """Why the owner exited ("owner ended" or "owner failed"), or ``None``."""
        return self._exited

    def start(
        self, *, on_exit: Callable[[SessionOwner], None] | None = None,
    ) -> asyncio.Task[None]:
        """Start the owner task; ``on_exit(owner)`` runs once when it exits."""
        if self._task is not None:
            raise RuntimeError(f"owner for {self.session_id} already started")
        self._loop = asyncio.get_running_loop()
        self._crashed = self._loop.create_future()
        self._on_exit = on_exit
        self._task = contextvars.Context().run(
            self._loop.create_task, self._run(), name=f"session-owner:{self.session_id}",
        )
        self._task.add_done_callback(self._task_done, context=contextvars.Context())
        return self._task

    # -- sending -------------------------------------------------------------

    def enqueue(self, message: Message) -> Envelope:
        """Queue ``message``; a command gets a reply future on the envelope.

        Raises :class:`~.messages.InboxClosed` once the owner has retired or
        exited, and :class:`~.messages.SelfSendError` for a command sent by
        this owner's running step.
        """
        loop = asyncio.get_running_loop()
        if self._loop is not None and loop is not self._loop:
            raise RuntimeError(f"owner for {self.session_id} runs on another event loop")
        if isinstance(message, Command) and self.in_step():
            raise SelfSendError(
                f"{message.kind.value} sent to session {self.session_id} by its own running step",
            )
        reply = loop.create_future() if isinstance(message, Command) else None
        envelope = self._inbox.put(message, reply=reply, now=loop.time())
        if isinstance(message, Command) and message.kind in SWEEPING:
            self._preempt()
        return envelope

    def withdraw(self, envelope: Envelope) -> bool:
        """Drop a command its caller gave up on, if the owner has not taken it yet."""
        return self._inbox.withdraw(envelope)

    def cancel_running(self, envelope: Envelope) -> asyncio.Task[Any] | None:
        """Cancel ``envelope``'s step if it is the one running; return its task.

        For a caller that would have cancelled the operation had it run it
        itself. The step's reply then settles with its outcome as usual: its
        result if it absorbs the cancellation and returns, unless a sweep
        preempted it. A step a sweep already cancelled is not cancelled again,
        so its cleanup is not interrupted; its task is still returned.
        """
        running = self._running
        if running is None or running.envelope is not envelope or running.task.done():
            return None
        running.cancel()
        return running.task

    def _post_event(self, event: Event) -> None:
        self._inbox.put(event, reply=None, now=asyncio.get_running_loop().time())

    # -- steps ---------------------------------------------------------------

    def _current_record(self, *, chain: bool = False) -> _Running | None:
        """The running or lingering step the running code belongs to, if any.

        With ``chain``, also when the running code belongs to a step of another
        owner that this step is waiting on.
        """
        mark = current_step()
        for running in (self._running, self._lingering):
            if running is None or running.task.done():
                continue
            seq = running.envelope.seq
            if mark == (self, seq) or (chain and in_chain(self, seq)):
                return running
        return None

    def in_step(self) -> bool:
        """Whether the running code belongs to this owner's step, or to a step it waits on.

        That is the running step and the tasks it created, and the steps of other
        owners that it is waiting on (they carry its mark, :mod:`.context`), or,
        once the owner has exited, the step it cancelled and those tasks, until
        the step ends.
        """
        return self._current_record(chain=True) is not None

    def runs_here(self) -> bool:
        """Whether the running code belongs to this owner's own step (not one it waits on).

        There, an operation on this session runs inline, as part of the step.
        """
        return self._current_record() is not None

    def queued_from(self, task: asyncio.Task[Any] | None) -> bool:
        """Whether a queued command was sent for ``task`` (its ``origin``).

        For a step whose bounded wait on ``task`` expired: that task may have
        been waiting on this owner in turn (3.3).
        """
        return task is not None and any(
            isinstance(envelope.message, Command) and envelope.message.origin is task
            for envelope in self._inbox.queued()
        )

    def owns(self, task: asyncio.Task[Any] | None) -> bool:
        """Whether ``task`` is this owner's own task or one of its effects."""
        return task is not None and (task is self._task or task in self._effects)

    def in_effect(self) -> bool:
        """Whether the running code belongs to one of this owner's effects."""
        return effect_owner() is self

    def preemptible_here(self) -> bool:
        """Whether the running code is the step task of a step Stop may preempt."""
        running = self._running
        mark = current_step()
        return (
            running is not None
            and running.sweepable
            and mark == (self, running.envelope.seq)
            and running.task is asyncio.current_task()
        )

    @contextlib.contextmanager
    def preemptible(self) -> Iterator[None]:
        """Mark a region of a swept step (:data:`~.messages.SWEPT`) that Stop may cancel.

        Only for regions whose cancellation cleanup is safe. Entered after a
        sweeping command was queued, it raises ``CancelledError`` at once.
        """
        running = self._current_record()
        if running is None:
            raise RuntimeError("preemptible() outside this owner's running step")
        if not running.sweepable:
            kind = running.envelope.message.kind.value
            raise RuntimeError(f"a {kind} step is not preemptible")
        if running is self._lingering:
            # The owner exited and cancelled this step; a step that absorbed that
            # cancellation enters no further region.
            raise asyncio.CancelledError(self._exited)
        if running.sweep_pending:
            running.preempted = True
            running.cancelled = True  # this refusal is the step's one cancellation
            raise asyncio.CancelledError(STOPPING)
        running.regions += 1
        try:
            yield
        finally:
            running.regions -= 1

    def _preempt(self) -> None:
        running = self._running
        if running is None or running.task.done() or not running.sweepable:
            return
        # Also set when a region is cancelled: a step that outlives the cancellation
        # (asyncio.wait_for can absorb one) must not enter another region.
        running.sweep_pending = True
        # Cancel once: neither a later sweeping command nor the step's own caller
        # (cancel_running) may interrupt the cleanup the first cancellation started
        # inside the region. A step its caller already cancelled still counts as
        # preempted, so its reply is "stopping" however it ends.
        if running.regions and not running.preempted:
            running.cancel(STOPPING)
            running.preempted = True

    # -- effects -------------------------------------------------------------

    def start_effect(
        self,
        kind: str,
        coro: Coroutine[Any, Any, Any],
        *,
        gens: Generations = Generations(),
        to_event: ToEvent = no_event,
        context: contextvars.Context | None = None,
        name: str | None = None,
    ) -> asyncio.Task[Any]:
        """Run ``coro`` as a registered effect whose outcome comes back as an event.

        By default the effect's finish only wakes the owner, and it starts in
        ``detached_context()``; ``context`` starts it in a copy of that
        context instead, with its step marks cleared.
        """
        return self._effects.start(
            kind, coro, gens=gens, to_event=to_event, context=context, name=name,
        )

    def effect_in_flight(self, kind: str) -> bool:
        return self._effects.in_flight(kind)

    def _record_crash(self, error: BaseException) -> None:
        if self._exited is None and self._crash is None:
            self._crash = error  # _run raises and reports it
            self._inbox.poke()
            if self._crashed is not None and not self._crashed.done():
                self._crashed.set_result(None)  # wakes a _dispatch held by a running step
            return
        # The owner has exited, or is already failing on an earlier crash.
        logger.error(
            "effect outcome for session owner %s could not become an event",
            self.session_id, exc_info=error,
        )

    # -- the loop ------------------------------------------------------------

    async def _run(self) -> None:
        reason = OWNER_ENDED
        try:
            while True:
                if self._crash is not None:
                    raise self._crash
                envelope = self._inbox.pop()
                if envelope is not None:
                    await self._dispatch(envelope)
                elif self._may_exit() or self._inbox.closed is not None:
                    # Only _close closes the inbox; closed under a live loop, it ends the
                    # owner rather than let wait() return at once forever.
                    return
                else:
                    await self._inbox.wait()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            reason = OWNER_FAILED
            logger.error("session owner %s failed", self.session_id, exc_info=exc)
            self._report_failure(exc)
            raise
        finally:
            self._close(reason)

    def _may_exit(self) -> bool:
        if len(self._effects) or len(self._inbox):
            return False
        if self._shutdown:
            return True
        try:
            return self._at_rest()
        except asyncio.CancelledError as exc:
            # Raised by the predicate itself (it is synchronous), not a cancellation of
            # the owner: as one, _run would skip on_failure.
            raise RuntimeError(
                f"at_rest for session owner {self.session_id} raised CancelledError",
            ) from exc

    async def _dispatch(self, envelope: Envelope) -> None:
        message = envelope.message
        if isinstance(message, Command):
            refusal = (
                STOPPING if envelope.superseded else SHUTTING_DOWN if self._shutdown else None
            )
            if refusal is not None:
                envelope.settle(error=CommandRefused(refusal))
                self._log_step(envelope, "", "", f"refused: {refusal}", 0.0)
                return
        loop = asyncio.get_running_loop()
        carried = message.context if isinstance(message, Command) else None
        context = carried.copy() if carried is not None else contextvars.copy_context()
        context.run(mark_step, self, envelope.seq)
        before = self._state()
        started = loop.time()
        task: asyncio.Task[Any] = context.run(
            loop.create_task, self._call_step(message),
            name=f"session-step:{self.session_id}:{message.kind.value}",
        )
        self._running = running = _Running(envelope, task, started)
        waiters: set[asyncio.Future[Any]] = {task}
        if self._crashed is not None:
            waiters.add(self._crashed)
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            running.cancel()
            raise
        if not task.done():
            # An effect's outcome could not become an event: the owner fails now
            # rather than when the step ends. _close settles the step's reply and
            # cancels the step.
            raise self._crash or RuntimeError(f"owner for {self.session_id} woke without a crash")
        self._running = None
        if isinstance(message, Command) and message.kind is CommandKind.SHUTDOWN:
            self._shutdown = True
        self._last_latency = latency = loop.time() - started
        outcome = self._settle(running)
        self._log_step(envelope, before, self._state(), outcome, latency)

    async def _call_step(self, message: Message) -> Any:
        if isinstance(message, Command):
            act_for(message.origin)
        return await self._step(self, message)

    def _state(self) -> str:
        try:
            return self._describe()
        except (Exception, asyncio.CancelledError):  # synchronous: never the owner's own
            logger.exception("describe for session owner %s raised", self.session_id)
            return "?"

    def _settle(self, running: _Running) -> str:
        envelope, task = running.envelope, running.task
        if isinstance(envelope.message, Event):
            if task.cancelled():
                raise RuntimeError(f"{envelope.message.kind.value} event step was cancelled")
            error = task.exception()
            if error is not None:
                raise error
            return "done"
        if task.cancelled():
            if running.preempted:
                envelope.settle(error=CommandRefused(STOPPING))
                return "preempted"
            envelope.settle(error=asyncio.CancelledError())
            return "cancelled"
        error = task.exception()
        if error is not None:
            envelope.settle(error=error)
            if not isinstance(error, Exception):
                raise error
            return f"error: {type(error).__name__}"
        if running.preempted:
            # The step absorbed its preemption (asyncio.wait_for can) and returned.
            envelope.settle(error=CommandRefused(STOPPING))
            return "preempted"
        envelope.settle(task.result())
        return "done"

    def _log_step(
        self, envelope: Envelope, before: str, after: str, outcome: str, latency: float,
    ) -> None:
        message = envelope.message
        gens = message.gens if isinstance(message, Event) else None
        logger.debug(
            "session %s step %s #%d%s: %s -> %s, %s in %.3fs",
            self.session_id, message.kind.value, envelope.seq,
            "" if gens is None else f" (launch {gens.launch_gen}, turn {gens.turn_gen})",
            before, after, outcome, latency,
        )

    # -- exit ----------------------------------------------------------------

    def _report_failure(self, error: BaseException) -> None:
        if self._on_failure is None:
            return
        try:
            self._on_failure(self, error)
        except (Exception, asyncio.CancelledError):  # synchronous: never the owner's own
            logger.exception("on_failure for session owner %s raised", self.session_id)

    def _close(self, reason: str) -> None:
        if self._exited is not None:
            return
        self._exited = reason
        for envelope in self._inbox.close(reason):
            if envelope.reply is not None:
                envelope.settle(error=OwnerGone(reason))
            else:
                logger.warning(
                    "dropped %s event for session %s: %s",
                    envelope.message.kind.value, self.session_id, reason,
                )
        running, self._running = self._running, None
        if running is not None:
            if running.envelope.reply is not None and not running.envelope.settled:
                running.envelope.settle(error=OwnerGone(reason))
            if not running.task.done():
                running.cancel()  # a no-op if a preemption already cancelled it
                running.task.add_done_callback(_retrieve)
                # The replies have failed, but the owner leaves its registry only once
                # the cancelled step has finished its cleanup: no replacement owner may
                # run that session's steps beside it.
                self._lingering = running
                running.task.add_done_callback(
                    lambda _task: self._notify_exit(), context=contextvars.Context(),
                )
                return
        self._notify_exit()

    def _notify_exit(self) -> None:
        if self._on_exit is not None:
            try:
                self._on_exit(self)
            except (Exception, asyncio.CancelledError):  # synchronous: never the owner's own
                logger.exception("on_exit for session owner %s raised", self.session_id)

    def _task_done(self, task: asyncio.Task[None]) -> None:
        # Closes an owner cancelled before its first step, which never ran _run.
        self._close(OWNER_ENDED)
        if not task.cancelled():
            task.exception()  # reported by _run; retrieved so asyncio does not log it again

    # -- inspection ----------------------------------------------------------

    @property
    def lingering_step(self) -> asyncio.Task[Any] | None:
        """The step this exited owner cancelled, while it is still cleaning up."""
        lingering = self._lingering
        return None if lingering is None or lingering.task.done() else lingering.task

    def lingering_for(self, envelope: Envelope) -> asyncio.Task[Any] | None:
        """:attr:`lingering_step`, if it is ``envelope``'s step."""
        lingering = self._lingering
        if lingering is None or lingering.envelope is not envelope:
            return None
        return self.lingering_step

    def ending(self) -> bool:
        """Whether a Stop, End or Shutdown is running or queued on this owner."""
        running = self._running
        if running is not None and running.envelope.message.kind in SWEEPING:
            return True
        return any(
            isinstance(envelope.message, Command) and envelope.message.kind in SWEEPING
            for envelope in self._inbox.queued()
        )

    def snapshot(self) -> OwnerSnapshot:
        now = asyncio.get_running_loop().time()
        running = self._running
        if running is None and self.lingering_step is not None:
            running = self._lingering
        oldest = self._inbox.oldest_unsettled()
        if running is not None and running.envelope.reply is not None:
            if not running.envelope.settled:
                enqueued = running.envelope.enqueued_at
                oldest = enqueued if oldest is None else min(oldest, enqueued)
        return OwnerSnapshot(
            session_id=self.session_id,
            state=self._state(),
            inbox_depth=len(self._inbox),
            effects=self._effects.snapshot(now),
            step=None if running is None else (
                running.envelope.message.kind.value, running.envelope.seq,
                now - running.started_at,
            ),
            last_step_latency=self._last_latency,
            oldest_reply_age=None if oldest is None else now - oldest,
            exited=self._exited,
        )


def current_owner() -> SessionOwner | None:
    """The owner of the innermost step the running code belongs to, if any."""
    mark = current_step()
    owner = mark[0] if mark is not None else None
    return owner if isinstance(owner, SessionOwner) else None


@contextlib.contextmanager
def step_preemptible() -> Iterator[None]:
    """Enter the running step's preemptible region if Stop may preempt that step.

    For handler code that runs both as a swept step (:data:`~.messages.SWEPT`)
    and elsewhere (another kind of step, or no owner at all), where it runs
    unchanged.
    """
    owner = current_owner()
    if owner is not None and owner.preemptible_here():
        with owner.preemptible():
            yield
    else:
        yield
