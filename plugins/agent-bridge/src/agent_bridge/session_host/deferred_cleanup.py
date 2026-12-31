"""Deadline-bounded awaits whose cancellation cleanup may outlive the deadline.

ssh-manager shields its subprocess cleanup from cancellation (a killed ``ssh``
is always reaped), so ``asyncio.wait_for`` around one of its calls returns only
once that cleanup has finished -- possibly well past the deadline.
:meth:`DeferredCleanup.within` instead returns at the deadline: it cancels the
operation and keeps its unfinished cleanup as a tracked task. The owner's
:meth:`DeferredCleanup.aclose` cancels and awaits that task within its own
bound; whatever is still running after that stays strongly referenced until it
settles. A cleanup task is never dropped, and its outcome is always retrieved
(and logged by exception type only).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterator
from typing import Any, TypeVar

log = logging.getLogger("agent-bridge.session-host.deferred-cleanup")

#: Default bound on :meth:`DeferredCleanup.aclose`.
CLOSE_TIMEOUT = 10.0

_T = TypeVar("_T")

#: Every deferred cleanup still running, whatever its owner's lifetime.
_RUNNING: set[asyncio.Future[Any]] = set()


def _retrieve(task: asyncio.Future[Any]) -> None:
    _RUNNING.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.debug("Deferred Session Host cleanup ended with %s", type(exc).__name__)


def retain_cleanup(task: asyncio.Task[_T]) -> asyncio.Task[_T]:
    _RUNNING.add(task)
    task.add_done_callback(_retrieve)
    return task


class DeferredCleanup:
    """Owns the cleanup of operations that :meth:`within` abandoned at a deadline."""

    def __init__(self) -> None:
        self._tasks: set[asyncio.Future[Any]] = set()
        self._active: set[asyncio.Future[Any]] = set()
        self._drain: asyncio.Task[None] | None = None
        self._retirement: asyncio.Task[None] | None = None
        self._retiring = False
        self._drains = 0

    @property
    def pending(self) -> int:
        """Abandoned operations whose cleanup has not finished yet."""
        return len(self._tasks)

    @property
    def admission_blocked(self) -> bool:
        return bool(self._retiring or self._drains or (self._drain is not None and not self._drain.done()))

    async def within(self, awaitable: Awaitable[_T], timeout: float) -> _T:
        """``await awaitable`` for at most ``timeout`` seconds.

        Raises ``TimeoutError`` at the deadline, and propagates the caller's
        cancellation, without waiting for the abandoned operation to unwind:
        that operation is cancelled and its cleanup tracked here instead.
        """
        task = asyncio.ensure_future(awaitable)
        self._active.add(task)
        try:
            if self.admission_blocked:
                raise ConnectionError("Session Host transport has closed")
            done, _pending = await asyncio.wait({task}, timeout=max(timeout, 0.0))
        except BaseException:
            self._adopt(task)
            raise
        finally:
            self._active.discard(task)
        if not done:
            self._adopt(task)
            raise TimeoutError
        return task.result()

    def _adopt(self, task: asyncio.Future[Any]) -> None:
        if task.done():
            _retrieve(task)
            return
        task.cancel()
        self._tasks.add(task)
        _RUNNING.add(task)
        task.add_done_callback(self._settled)

    def _settled(self, task: asyncio.Future[Any]) -> None:
        self._tasks.discard(task)
        _retrieve(task)

    async def aclose(self, timeout: float = CLOSE_TIMEOUT) -> None:
        """Cancel outstanding cleanup and await it for at most ``timeout`` seconds.

        Cleanup still running afterwards keeps running, referenced until it
        settles; it is never dropped.
        """
        tasks = set(self._tasks)
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks, timeout=max(timeout, 0.0))

    def start_retirement(self, cleanup: Callable[[], Awaitable[None]]) -> asyncio.Task[None]:
        """Start or reuse one finalizer after all operations using the resource."""
        existing = self._retirement
        if existing is not None and (
            not existing.done() or (not existing.cancelled() and existing.exception() is None)
        ):
            return existing
        self._retiring = True
        prior = self._drain
        self._retirement = self._start_cleanup(cleanup, after=prior)
        return self._retirement

    @contextlib.contextmanager
    def draining(self, cleanup: Callable[[], Awaitable[None]]) -> Iterator[tuple[asyncio.Task[None], Callable[[], None]]]:
        """Pause admission while draining; commit only after the owner has retired."""
        self._drains += 1

        def commit() -> None:
            self._retiring = True

        try:
            if self._retirement is not None:
                task = self._retirement
            else:
                if self._drain is None or self._drain.done():
                    self._drain = self._start_cleanup(cleanup)
                task = self._drain
            yield task, commit
        finally:
            self._drains -= 1

    def _start_cleanup(
        self, cleanup: Callable[[], Awaitable[None]], *, after: asyncio.Task[None] | None = None,
    ) -> asyncio.Task[None]:
        tasks = self._active | self._tasks
        if after is not None:
            tasks.add(after)
        for task in self._active:
            task.cancel()

        async def finish() -> None:
            if tasks:
                await asyncio.wait(tasks)
            await cleanup()

        return retain_cleanup(asyncio.create_task(finish()))

    async def retire(self, cleanup: Callable[[], Awaitable[None]], timeout: float) -> bool:
        """Retain one finalizer and report whether it settled within the caller's bound."""
        task = self.start_retirement(cleanup)
        done, _ = await asyncio.wait({task}, timeout=max(timeout, 0.0))
        if done:
            task.result()
        return bool(done)
