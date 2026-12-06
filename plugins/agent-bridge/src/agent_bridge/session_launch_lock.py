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
from collections.abc import AsyncIterator
from typing import Any

__all__ = ["SessionLaunchLock", "end_lock_scope", "launch_lock_held", "launch_lock_scope"]

_HELD: contextvars.ContextVar[frozenset[object]] = contextvars.ContextVar(
    "agent_bridge_session_launch_locks", default=frozenset(),
)


class SessionLaunchLock(asyncio.Lock):
    """An ``asyncio.Lock`` that marks the context (and child tasks) holding it."""

    def __init__(self) -> None:
        super().__init__()
        self._token: object | None = None

    async def acquire(self) -> bool:
        await super().acquire()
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
    async with session._lifecycle_lock:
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
