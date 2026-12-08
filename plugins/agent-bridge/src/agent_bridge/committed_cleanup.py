"""Cleanup a committed launch fence owes, owned to its end through a cancellation.

A launch fence's ``apply`` takes a launch's forward and relay supervisors out
of the manager's maps when its index transaction commits (a retirement, a
detach, a stop). From then on nothing else will stop those handles: no map
holds them and no indexed launch is left to drive a later cleanup. An index
transaction runs in a worker thread and holds a cancellation until it
finishes (``run_off_loop``), so a caller's deadline or a shutdown that
arrives meanwhile is re-raised right after the commit. These helpers make the
owed teardown run anyway, before that cancellation propagates.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import NoReturn

log = logging.getLogger(__name__)


class CommitWatch:
    """A fence ``apply`` that records that its commit landed (``apply`` runs only then).

    ``committed`` is set before the wrapped ``apply`` runs, so a caller owes
    the cleanup even when that ``apply`` or the settlement after it fails.
    """

    __slots__ = ("_apply", "committed")

    def __init__(self, apply: Callable[[], object] | None = None) -> None:
        self._apply = apply
        self.committed = False

    def __call__(self) -> None:
        self.committed = True
        if self._apply is not None:
            self._apply()


async def finish_committed(
    cleanup: Callable[[], Awaitable[object]],
    kill: Callable[[], object],
    what: str,
    *,
    interrupted: bool = False,
) -> None:
    """Run a committed launch's handle ``cleanup``; never abandon it to a cancellation.

    ``cleanup`` is the graceful (bounded) stop; ``kill`` the synchronous
    teardown of the same handles. A cancellation -- one already caught by the
    caller (``interrupted``) or one arriving during ``cleanup`` -- kills the
    handles at once, so a caller's deadline stays bounded, waits for the
    cancelled ``cleanup`` to settle and only then is re-raised. A ``cleanup``
    that fails, or is cancelled by a loop shutdown, also falls back to
    ``kill``.
    """
    killed = False

    def kill_once() -> None:
        nonlocal killed
        if killed:
            return
        killed = True
        try:
            kill()
        except Exception as exc:
            log.warning("%s: forced teardown failed: %s", what, exc)

    if interrupted:
        kill_once()
        raise asyncio.CancelledError
    task = asyncio.ensure_future(cleanup())
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            interrupted = True
            kill_once()
            task.cancel()
    if task.cancelled():
        kill_once()
    elif task.exception() is not None:
        log.warning("%s failed: %s", what, task.exception())
        kill_once()
    if interrupted:
        raise asyncio.CancelledError


async def run_owned(cleanup: Callable[[], Awaitable[object]], what: str) -> bool:
    """Run the ``cleanup`` a launch's only holder owes to its end; whether it was cancelled.

    Nothing else holds the launch, so a cancellation never abandons the
    cleanup midway: it is held until the cleanup ends (each of its steps
    bounds itself) and reported for the caller to re-raise. A failure is
    logged.
    """
    task = asyncio.ensure_future(cleanup())
    interrupted = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            interrupted = True
    if not task.cancelled() and task.exception() is not None:
        log.warning("%s failed: %s", what, task.exception())
    return interrupted


async def finish_owned(cleanup: Callable[[], Awaitable[object]], what: str) -> NoReturn:
    """Run the ``cleanup`` a cancelled caller owes to its end (:func:`run_owned`), then re-raise.

    For a launch whose caller was cancelled before it could hand the launch on.
    """
    await run_owned(cleanup, what)
    raise asyncio.CancelledError
