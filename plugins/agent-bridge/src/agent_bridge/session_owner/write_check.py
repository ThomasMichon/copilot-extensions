"""The session-state write check that admits only the session's owner.

:func:`owner_write_check` builds the check ``session_state.publish`` runs
before every write of a session's ``status``, ``client`` or ``_prompt_task``.
It admits a write from:

- the session owner's running step, and the tasks that step created;
- one of the owner's registered effects;
- the owner's own task (its exit path).

Every other write is flagged: from a session with no live owner, or from
outside its owner's step and effects. It still has to run on an event loop
thread. Installing the check (``session_state.install_write_check``) is the
migration's job once every entrypoint routes through the owner; until then
the default loop-thread check stays installed.
"""

from __future__ import annotations

import asyncio
from typing import Any

from ..session_state import WriteCheck
from .registry import OwnerRegistry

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
        if owner is None or owner.exited is not None:
            return NO_OWNER
        if owner.loop is not loop:
            return OUTSIDE_OWNER
        if owner.in_step() or owner.owns(asyncio.current_task()):
            return None
        return OUTSIDE_OWNER

    return check
