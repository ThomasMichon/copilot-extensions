"""The registry of one owner's effect tasks.

An effect is the slow part of an operation -- ACP init, a cancel and its
settle, a reattach, a reap -- run as its own task so the owner keeps deciding
other messages meanwhile. :meth:`EffectRegistry.start` registers the task, with
its kind and the generations it started under, before the task's first step,
and a done-callback turns its outcome, including an exception or a
cancellation, into an event for the owner's inbox. An effect never changes
session state itself; the owner does that when it decides the event.

Effects start through ``session_launch_lock.detached_context``: they hold no
launch lock and are not part of the step that started them, so a command they
send their own owner is sequenced after that step. A caller may instead give
the context an effect starts in, such as a copy of its own that keeps a launch
lock mark; the step marks are cleared from it either way. The effect's context
names its owner (``context.mark_effect``), so the owner admits the effect's
writes and those of the tasks it creates. An owner that exits leaves its
effects running; their events are then dropped and logged.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from ..session_launch_lock import detached_context
from .context import clear_step, mark_effect
from .messages import Event, Generations, InboxClosed

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EffectOutcome:
    """How an effect task finished: a result, an error, or cancelled."""

    kind: str
    gens: Generations
    result: Any = None
    error: BaseException | None = None
    cancelled: bool = False


@dataclass(frozen=True)
class EffectInfo:
    kind: str
    gens: Generations
    started_at: float


ToEvent = Callable[[EffectOutcome], Event | None]
"""Turns an effect's outcome into the event its owner decides, or ``None``."""


def no_event(outcome: EffectOutcome) -> None:
    """A ``to_event`` for an effect whose finish only wakes its owner."""
    return None


class EffectRegistry:
    """One owner's running effects.

    ``post`` delivers an outcome event to the owner's inbox and raises
    :class:`~.messages.InboxClosed` once the owner has exited. ``wake`` tells
    the owner an effect finished with no event, so it can look again at
    whether it may retire. ``crash`` fails the owner, for a ``to_event`` that
    raised: that event is lost, so the owner can no longer trust its state.
    """

    def __init__(
        self,
        post: Callable[[Event], None],
        crash: Callable[[BaseException], None],
        wake: Callable[[], None],
        *,
        label: str = "",
        token: object = None,
    ) -> None:
        self._post = post
        self._crash = crash
        self._wake = wake
        self._label = label
        self._token = self if token is None else token
        self._tasks: dict[asyncio.Task[Any], EffectInfo] = {}

    def __len__(self) -> int:
        return len(self._tasks)

    def __contains__(self, task: object) -> bool:
        return task in self._tasks

    def start(
        self,
        kind: str,
        coro: Coroutine[Any, Any, Any],
        *,
        gens: Generations,
        to_event: ToEvent,
        context: contextvars.Context | None = None,
        name: str | None = None,
    ) -> asyncio.Task[Any]:
        """Run ``coro`` as a registered effect task and return the task.

        ``context`` is the context to start it in (a copy is used), by default
        ``detached_context()``.
        """
        loop = asyncio.get_running_loop()
        ctx = detached_context() if context is None else context.copy()
        ctx.run(clear_step)
        ctx.run(mark_effect, self._token)
        task: asyncio.Task[Any] = ctx.run(
            loop.create_task, coro, name=name or f"effect:{self._label}:{kind}",
        )
        # create_task only schedules the first step, so the task is registered
        # before its coroutine runs at all.
        self._tasks[task] = EffectInfo(kind, gens, loop.time())
        task.add_done_callback(
            lambda done: self._finished(done, to_event), context=detached_context(),
        )
        return task

    def in_flight(self, kind: str) -> bool:
        """Whether an effect of ``kind`` is running: one inspection per kind."""
        return any(info.kind == kind for info in self._tasks.values())

    def snapshot(self, now: float) -> tuple[tuple[str, Generations, float], ...]:
        """Each running effect's kind, generations and age."""
        return tuple(
            (info.kind, info.gens, now - info.started_at) for info in self._tasks.values()
        )

    def _finished(self, task: asyncio.Task[Any], to_event: ToEvent) -> None:
        info = self._tasks.pop(task)
        if task.cancelled():
            outcome = EffectOutcome(info.kind, info.gens, cancelled=True)
        elif (error := task.exception()) is not None:
            outcome = EffectOutcome(info.kind, info.gens, error=error)
        else:
            outcome = EffectOutcome(info.kind, info.gens, result=task.result())
        try:
            event = to_event(outcome)
        except Exception as exc:  # the outcome is lost: fail the owner
            self._crash(exc)
            return
        except asyncio.CancelledError as exc:
            # Not a cancellation of the owner: as one, _run would skip on_failure.
            lost = RuntimeError(f"converting the {info.kind} effect's outcome was cancelled")
            lost.__cause__ = exc
            self._crash(lost)
            return
        if event is None:
            self._wake()
            return
        try:
            self._post(event)
        except InboxClosed:
            logger.warning(
                "dropped %s event from %s effect: owner %s has exited",
                event.kind.value, info.kind, self._label,
            )
