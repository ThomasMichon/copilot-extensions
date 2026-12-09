"""The session-state write check that admits only the session's owner.

:func:`owner_write_check` builds the check ``session_state.publish`` runs
before every write of a session's ``status``, ``client`` or ``_prompt_task``.
It admits a write from:

- the session owner's running step, and the tasks that step created, and the
  steps of other owners that step waits on;
- one of the owner's registered effects, and the tasks an effect created;
- the owner's own task (its exit path);
- after the owner has exited, the step it cancelled and that step's tasks,
  until the step ends, so its cleanup can still write. The registry starts no
  replacement owner until then, so these writes never interleave with one.

Every other write is flagged: from a session with no live owner (including an
exited owner's effects, which a replacement owner may already run beside), or
from outside its owner's step and effects. It still has to run on an event loop
thread.

Not every writer goes through an owner yet: R3b routes the per-session manager
entrypoints, while passes such as the heartbeat, startup reattach and cold
recovery still write directly. So the bridge installs the check in observe
mode (:func:`observing`): the loop-thread check still decides, and what the
owner check would flag is logged once per reason and call site at debug level,
to find the writers left to convert.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable
from typing import Any

from .. import session_state
from ..session_state import WriteCheck
from .registry import OwnerRegistry

logger = logging.getLogger(__name__)

NO_OWNER = "with no session owner"
OUTSIDE_OWNER = "outside its session owner's step or effects"


def owner_write_check(registry: OwnerRegistry) -> WriteCheck:
    """A write check that admits only ``registry``'s owner of the written session."""

    def check(session: Any) -> str | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return "outside an event loop thread"
        owner = registry.peek(session.session_id)
        if owner is None:
            return NO_OWNER
        if owner.loop is loop and owner.in_step():
            return None  # the running step, or an exited owner's step still cleaning up
        if owner.exited is not None:
            return NO_OWNER
        if owner.loop is not loop:
            return OUTSIDE_OWNER
        if owner.in_effect() or owner.owns(asyncio.current_task()):
            return None
        return OUTSIDE_OWNER

    return check


def observing(
    base: WriteCheck, registry: Callable[[], OwnerRegistry | None],
) -> WriteCheck:
    """``base``, logging what the owner check of ``registry()`` would flag.

    ``registry`` is read at each write, so it follows a registry that is
    replaced. Each reason is logged once per call site, at debug level; only
    ``base`` decides.
    """
    checks: dict[int, tuple[OwnerRegistry, WriteCheck]] = {}
    seen: set[str] = set()

    def check(session: Any) -> str | None:
        current = registry()
        if current is not None:
            cached = checks.get(id(current))
            if cached is None or cached[0] is not current:
                checks.clear()
                cached = checks[id(current)] = (current, owner_write_check(current))
            observed = cached[1](session)
            if observed is not None:
                key = f"{observed}@{_call_site()}"
                if key not in seen:
                    seen.add(key)
                    logger.debug("session state written %s (owner check; %s)", observed, key)
        return base(session)

    return check


def _call_site() -> str:
    skip = {__file__, session_state.__file__}
    frame = inspect.currentframe()
    while frame is not None and frame.f_code.co_filename in skip:
        frame = frame.f_back
    return "<unknown>" if frame is None else f"{frame.f_code.co_filename}:{frame.f_lineno}"
