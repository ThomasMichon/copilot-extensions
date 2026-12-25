"""Per-session work a maintenance pass starts but never waits out.

A heartbeat or startup pass that must reach several Session Hosts (an owed
stop, a queue recovery) runs each reach as an owned task and waits for them
together under ONE pass budget, so hanging Hosts cost a pass its budget once,
not a timeout each. A reach still running at the budget keeps running -- at
most one per session and family -- and later passes skip that session until
it ends. Each reach counts as remote work in flight (``_remote_reap_tasks``)
from the moment it is created, before the pass first awaits, so a pass that
is itself cancelled while it waits never leaves a reach unaccounted for;
shutdown cancels what is left (:func:`cancel_all`).
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable, Coroutine, Mapping
from typing import TYPE_CHECKING, Any

from .session_launch_lock import detached_context

if TYPE_CHECKING:
    from .session_manager import SessionManager

PASS_BUDGET_S = 5.0
_CANCEL_GRACE_S = 1.0
_ATTR = "_owned_pass_tasks"


def _family(manager: SessionManager, family: str) -> dict[str, asyncio.Task[Any]]:
    families: dict[str, dict[str, asyncio.Task[Any]]] = manager.__dict__.setdefault(_ATTR, {})
    return families.setdefault(family, {})


def running(manager: SessionManager, family: str, key: str) -> bool:
    task = _family(manager, family).get(key)
    return task is not None and not task.done()


def _forget(manager: SessionManager, family: str, key: str, task: asyncio.Task[Any]) -> None:
    tasks = _family(manager, family)
    if tasks.get(key) is task:
        del tasks[key]
    if not task.cancelled():
        task.exception()  # the work reports its own failures


async def run_pass(
    manager: SessionManager,
    family: str,
    work: Mapping[str, Callable[[], Coroutine[Any, Any, Any]]],
    *,
    budget: float | None = None,
) -> dict[str, Any]:
    """Start each key's work unless it is still running; wait for all under ``budget``.

    ``budget`` defaults to :data:`PASS_BUDGET_S`. Returns the outcome (result
    or exception) of the work that ended in time.
    """
    budget = PASS_BUDGET_S if budget is None else budget
    loop = asyncio.get_running_loop()
    tasks = _family(manager, family)
    started: dict[str, asyncio.Task[Any]] = {}
    for key, start in work.items():
        if running(manager, family, key):
            continue
        task: asyncio.Task[Any] = detached_context().run(loop.create_task, start())
        task.set_name(f"{family}:{key}")
        tasks[key] = started[key] = task
        task.add_done_callback(functools.partial(_forget, manager, family, key))
        # Owned before this pass's first await: cancelling the pass while it
        # waits leaves the reach running, and accounted for, not orphaned.
        manager._remote_reap_tasks.add(task)
        task.add_done_callback(manager._remote_reap_tasks.discard)
    if started and budget > 0:
        await asyncio.wait(started.values(), timeout=budget)
    outcomes: dict[str, Any] = {}
    for key, task in started.items():
        if task.done() and not task.cancelled():
            exc = task.exception()
            outcomes[key] = exc if exc is not None else task.result()
    return outcomes


async def cancel_all(manager: SessionManager, *, grace: float = _CANCEL_GRACE_S) -> int:
    """Cancel every owned reach still running; returns how many were cancelled."""
    families: dict[str, dict[str, asyncio.Task[Any]]] = manager.__dict__.get(_ATTR, {})
    tasks = [task for tasks in families.values() for task in tasks.values() if not task.done()]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=grace)
    return len(tasks)
