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
from collections.abc import AsyncIterator, Awaitable
from typing import Any, Literal, TypeVar

from .session_owner.context import clear_step

__all__ = [
    "SessionLaunchLock", "bounded", "deadline_scope", "detached_context", "end_lock_scope",
    "end_preempts_reconnect", "launch_lock_epoch", "launch_lock_held", "launch_lock_scope",
]

_T = TypeVar("_T")
_HELD: contextvars.ContextVar[frozenset[object]] = contextvars.ContextVar(
    "agent_bridge_session_launch_locks", default=frozenset(),
)


class SessionLaunchLock(asyncio.Lock):
    """An ``asyncio.Lock`` that marks the context (and child tasks) holding it."""

    def __init__(self) -> None:
        super().__init__()
        self._token: object | None = None
        self.generation = 0

    async def acquire(self) -> Literal[True]:
        await super().acquire()
        self.generation += 1
        token = self._token = object()
        _HELD.set(_HELD.get() | {token})
        return True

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


async def bounded(operation: Awaitable[_T], timeout: float) -> _T:
    """``asyncio.wait_for(operation, timeout)`` in the CURRENT task (:func:`deadline_scope`).

    A session owner's cancel-once guard sees a cancellation pending on its
    step's own task, never one a ``wait_for`` timeout left pending on a child.
    """
    async with deadline_scope(asyncio.get_running_loop().time() + timeout):
        return await operation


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


def end_preempts_reconnect(session: Any) -> bool:
    """Whether an end runs beside the session's reconnect instead of after it.

    A remote ACP session never owns a Session Host launch, and its reconnect
    holds the lifecycle lock across the old client's shutdown, so ending it
    must preempt that reconnect rather than queue behind it.
    """
    return getattr(getattr(session, "target", None), "type", None) == "remote-acp"


def end_lock_scope(session: Any) -> contextlib.AbstractAsyncContextManager[None]:
    """The lock an end takes: the launch lock, unless no Host can be launched
    (:func:`end_preempts_reconnect`)."""
    if end_preempts_reconnect(session):
        return contextlib.nullcontext()
    return launch_lock_scope(session)
