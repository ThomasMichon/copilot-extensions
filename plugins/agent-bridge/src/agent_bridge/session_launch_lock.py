"""The per-session launch lock: one in-process owner of a session's launch.

A session's ``_lifecycle_lock`` serializes every launch-bound operation --
stop, cold drain, forward refresh, reattach, liveness reap, recovery outcomes,
relaunch and release -- for its whole duration, awaits included. Holding it
is what makes a same-process replacement launch impossible while an operation
awaits; the Session Host index's commit-time compare-and-set covers the other
bridges. The lock also marks its holder's context, so a nested step -- even
one ``asyncio.wait_for`` runs in a child task -- can tell "my own operation
holds the lock" from "another operation is in flight". The mark lapses on
release, so a task that outlives the operation is never treated as holding it.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import sys
from collections.abc import AsyncIterator
from typing import Any, Literal

from .session_owner.context import clear_step

__all__ = [
    "SessionLaunchLock", "deadline_scope", "detached_context", "end_lock_scope",
    "launch_lock_epoch", "launch_lock_held", "launch_lock_scope",
]

_HELD: contextvars.ContextVar[frozenset[object]] = contextvars.ContextVar(
    "agent_bridge_session_launch_locks", default=frozenset(),
)


class SessionLaunchLock(asyncio.Lock):
    """An ``asyncio.Lock`` that marks the context (and child tasks) holding it."""

    def __init__(self) -> None:
        super().__init__()
        self._token: object | None = None
        self.generation = 0
        self._waiting = 0

    async def acquire(self) -> Literal[True]:
        self._waiting += 1
        try:
            await super().acquire()
        finally:
            self._waiting -= 1
        self.generation += 1
        token = self._token = object()
        _HELD.set(_HELD.get() | {token})
        return True

    async def acquire_if_idle(self) -> bool:
        """Take the lock without yielding, including during waiter handoff."""
        if self.locked() or self._waiting:
            return False
        return await self.acquire()

    def release(self) -> None:
        token, self._token = self._token, None
        held = _HELD.get()
        if token in held:
            _HELD.set(held - {token})
        super().release()

    def held_in_context(self) -> bool:
        return self.locked() and self._token is not None and self._token in _HELD.get()


def deadline_scope(when: float) -> contextlib.AbstractAsyncContextManager[Any]:
    """Bound awaits by loop time ``when`` in the CURRENT task.

    Unlike ``asyncio.wait_for`` (a child task on Python 3.11), a launch lock
    acquired under this scope marks the caller's own context.
    """
    if sys.version_info >= (3, 11):
        return asyncio.timeout_at(when)
    raise RuntimeError("agent-bridge requires Python 3.11 or newer")


def detached_context() -> contextvars.Context:
    """A copy of the current context that holds no launch lock.

    For a task that outlives the operation spawning it: it must take the
    session lock itself rather than inherit its spawner's hold. Nor is it part
    of the session owner step that spawned it, if any.
    """
    ctx = contextvars.copy_context()
    ctx.run(_HELD.set, frozenset())
    ctx.run(clear_step)
    return ctx


def launch_lock_epoch(session: Any) -> int | None:
    """How many operations have held ``session``'s launch lock, if that is settled.

    ``None`` while another operation holds it (that holder's later effects
    would not show in the count) or when the lock does not count holders.
    A later reading of exactly one more is proof that only one operation --
    the reader's own -- has held the lock in between.
    """
    lock = getattr(session, "_lifecycle_lock", None)
    generation = getattr(lock, "generation", None)
    if lock is None or not isinstance(generation, int):
        return None
    if lock.locked() and not launch_lock_held(session):
        return None
    return generation


def launch_lock_held(session: Any) -> bool:
    """Whether the running operation holds ``session``'s launch lock."""
    held = getattr(getattr(session, "_lifecycle_lock", None), "held_in_context", None)
    return bool(held()) if callable(held) else False


@contextlib.asynccontextmanager
async def launch_lock_scope(session: Any) -> AsyncIterator[None]:
    """Hold ``session``'s launch lock for the block, reusing the caller's hold.

    A nested launch-bound step runs inside its caller's hold instead of
    deadlocking on it. Take it before the CodeSpace ownership lock.
    """
    if launch_lock_held(session):
        yield
        return
    lock = getattr(session, "_lifecycle_lock", None)
    if lock is None:
        # A real Session always carries one; a lightweight stand-in gets its own.
        lock = SessionLaunchLock()
        session._lifecycle_lock = lock
    async with lock:
        yield


def end_lock_scope(session: Any) -> contextlib.AbstractAsyncContextManager[None]:
    """The lock an end takes: the launch lock, unless no Host can be launched.

    A remote ACP session never owns a Session Host launch, and its reconnect
    holds the lifecycle lock across the old client's shutdown, so ending it
    must preempt that reconnect rather than queue behind it.
    """
    if getattr(getattr(session, "target", None), "type", None) == "remote-acp":
        return contextlib.nullcontext()
    return launch_lock_scope(session)
