"""Cleanup a committed launch fence owes, owned to its end through a cancellation.

A launch fence's ``apply`` takes a launch's forward and relay supervisors out
of the manager's maps when its index transaction commits (a retirement, a
detach, a stop). From then on nothing else will stop those handles: no map
holds them and no indexed launch is left to drive a later cleanup. An index
transaction runs on the index writer thread and, once started, holds a
cancellation until it finishes (``run_index_job``; one that has not started
is withdrawn and commits nothing), so a caller's deadline or a shutdown that
arrives meanwhile is re-raised right after the commit. These helpers make the
owed teardown run anyway, before that cancellation propagates.

A rollback's irreversible step (the pinned kill, a far-side stop) is the one
that must not be skipped. Each graceful step before it (closing a socket or
stream) is awaited with :func:`step_held`, so a cancellation landing there --
including the one a loop shutdown delivers to every Task -- ends that step
only, never the rollback. A step that must finish runs with :func:`run_held`;
the stops of a launch's local holders (its relays and forward) run with
:func:`settle_held`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from typing import NoReturn, TypeVar

log = logging.getLogger(__name__)
_T = TypeVar("_T")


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


async def step_held(step: Callable[[], Awaitable[object]]) -> bool:
    """Await a best-effort cleanup ``step``; whether a cancellation landed in it.

    A failure is ignored. A cancellation ends this step but not the caller's
    cleanup, which goes on to its irreversible step and re-raises afterwards:
    ``contextlib.suppress(Exception)`` would let a ``CancelledError`` skip it.
    """
    try:
        await step()
    except asyncio.CancelledError:
        return True
    except Exception as exc:
        log.debug("Best-effort cleanup step failed: %s", exc)
    return False


# How many times a cancelled cleanup task is started again. Each new task is
# cancelled only by another cancellation of every Task (a loop shutdown
# cancels each Task it found once), so one more run is the norm.
_ATTEMPTS = 3


async def _held(
    step: Callable[[], Awaitable[_T]], *, rerun_begun: bool,
) -> tuple[asyncio.Future[_T], bool]:
    """Run ``step`` as its own task, holding a cancellation of the caller until it ends.

    Returns ``step``'s settled outcome and whether a cancellation reached the
    caller meanwhile. A loop shutdown cancels every Task, this one too, and a
    Task cancelled before its first step runs none of ``step``; the caller --
    still running -- starts it again as a new task, which a cancellation of
    the caller never reaches. With ``rerun_begun`` (an idempotent ``step``)
    it also starts again a ``step`` the cancellation cut short. A new task
    is started at most :data:`_ATTEMPTS` times in all. A ``step`` that ends
    cancelled while no cancellation reached the caller raised
    ``CancelledError`` itself (a shutdown cancels the caller as well), so
    it is not started again.
    """
    interrupted = False
    for attempt in range(_ATTEMPTS):
        began = False

        async def tracked() -> _T:
            nonlocal began
            began = True
            return await step()

        task = asyncio.ensure_future(tracked())
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                interrupted = True
        if not (task.cancelled() and interrupted) or (began and not rerun_begun):
            break
        if attempt + 1 < _ATTEMPTS:
            log.warning("Cleanup cancelled before it could finish; starting it again")
    else:
        log.warning("Cleanup cancelled %d times; giving it up", _ATTEMPTS)
    return task, interrupted


def _settled(outcome: asyncio.Future[_T], interrupted: bool, what: str) -> tuple[_T | None, bool]:
    """``outcome``'s result (``None`` when it failed) and whether the caller was cancelled.

    Only a cancellation that reached the caller is reported. A step that
    ended cancelled without one raised ``CancelledError`` itself: it failed,
    and is logged like any other failure.
    """
    if outcome.cancelled():
        if not interrupted:
            log.warning("%s failed: it raised CancelledError itself", what)
        return None, interrupted
    if outcome.exception() is not None:
        log.warning("%s failed: %s", what, outcome.exception())
        return None, interrupted
    return outcome.result(), interrupted


async def run_held(step: Callable[[], Awaitable[_T]], what: str) -> tuple[_T | None, bool]:
    """Run an idempotent irreversible ``step`` to its end; (its result, cancelled).

    A cancellation of the caller is held until ``step`` ends; a ``step`` a
    loop shutdown cancelled as well is started again (:func:`_held`), where
    a repeat only re-proves its outcome. A failure yields ``None`` and is
    logged (:func:`_settled`).
    """
    outcome, interrupted = await _held(step, rerun_begun=True)
    return _settled(outcome, interrupted, what)


async def run_owned(cleanup: Callable[[], Awaitable[object]], what: str) -> bool:
    """Run the ``cleanup`` a launch's only holder owes to its end; whether it was cancelled.

    Nothing else holds the launch, so a cancellation never abandons the
    cleanup midway: it is held until the cleanup ends (each of its steps
    bounds itself and holds a cancellation landing in it, :func:`step_held`)
    and reported for the caller to re-raise. A cleanup task a loop shutdown
    cancelled before it began is started again (:func:`_held`). A failure
    is logged (:func:`_settled`).
    """
    outcome, interrupted = await _held(cleanup, rerun_begun=False)
    return _settled(outcome, interrupted, what)[1]


async def settle_held(stops: Iterable[Callable[[], Awaitable[object]]], what: str) -> bool:
    """Run each holder's ``stop`` to its end, in order; whether a cancellation landed.

    For a launch that fails while it holds several handles (a forward, its
    relays). Each ``stop`` is idempotent and runs as :func:`run_held` does:
    a cancellation of the caller is held until that stop ends, a stop a loop
    shutdown cut short is started again, and every later stop still runs.
    The caller re-raises a cancellation once, after all of them have
    settled. A failed stop is logged, one that raised ``CancelledError``
    itself included: that is not a cancellation of the caller.
    """
    interrupted = False
    for stop in stops:
        outcome, cut = await _held(stop, rerun_begun=True)
        interrupted = _settled(outcome, cut, what)[1] or interrupted
    return interrupted


async def finish_owned(cleanup: Callable[[], Awaitable[object]], what: str) -> NoReturn:
    """Run the ``cleanup`` a cancelled caller owes to its end (:func:`run_owned`), then re-raise.

    For a launch whose caller was cancelled before it could hand the launch on.
    """
    await run_owned(cleanup, what)
    raise asyncio.CancelledError
