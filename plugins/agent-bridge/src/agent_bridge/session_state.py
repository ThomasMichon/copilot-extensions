"""The single write point for a session's lifecycle fields.

A :class:`~agent_bridge.session_manager.Session`'s ``status``, ``client`` and
``_prompt_task`` change only through :func:`publish` (construction aside).
Funnelling the writes gives the per-session owner one place to check that
every write comes from the owner's task or one of its registered effects
(``efforts/active/installation-independent-sessions/session-owner.md``).

Until that owner exists, the installed check only requires a write to run on
an event loop thread: the bridge mutates session state on its loop, never
from a worker thread. A failed check logs a warning once per call site; with
``AGENT_BRIDGE_STRICT_SESSION_WRITES=1`` it raises :class:`RuntimeError`
before writing instead.

Hydration is exempt. Inside :func:`hydrating`, the manager rebuilds sessions
from the database, or imports a native conversation as a new session, before
anything else can reach them, possibly from a CLI that has no loop or from a
worker thread.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

log = logging.getLogger("agent-bridge")

STRICT_ENV = "AGENT_BRIDGE_STRICT_SESSION_WRITES"

WriteCheck = Callable[[Any], "str | None"]

_UNSET: Any = object()
_warned: set[str] = set()
_hydrating: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "agent_bridge_session_hydrating", default=False,
)


@contextmanager
def hydrating() -> Iterator[None]:
    """Exempt this context's writes from the check while sessions are rebuilt."""
    token = _hydrating.set(True)
    try:
        yield
    finally:
        _hydrating.reset(token)


def on_loop_thread(session: Any) -> str | None:
    """The default write check: the write must run on an event loop thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return "outside an event loop thread"
    return None


_check: WriteCheck = on_loop_thread


def install_write_check(check: WriteCheck) -> WriteCheck:
    """Install the check :func:`publish` runs before every write; return the previous one.

    ``check(session)`` returns ``None`` to allow the write, or a short reason
    to flag it. The session owner installs a check that admits its own task
    and its registered effects.
    """
    global _check
    previous, _check = _check, check
    return previous


def publish(
    session: Any,
    *,
    status: Any = _UNSET,
    client: Any = _UNSET,
    prompt_task: Any = _UNSET,
) -> None:
    """Set any of ``session``'s ``status``, ``client`` and ``_prompt_task``.

    The given fields change together, with no await between them.
    """
    if status is _UNSET and client is _UNSET and prompt_task is _UNSET:
        raise TypeError("publish() needs at least one field")
    reason = None if _hydrating.get() else _check(session)
    if reason is not None:
        _flag(reason)
    if client is not _UNSET:
        session.client = client
    if prompt_task is not _UNSET:
        session._prompt_task = prompt_task
    if status is not _UNSET:
        session.status = status


def _flag(reason: str) -> None:
    site = _call_site()
    if os.environ.get(STRICT_ENV) == "1":
        raise RuntimeError(f"session state written {reason} (from {site})")
    key = f"{reason}@{site}"
    if key not in _warned:
        _warned.add(key)
        log.warning("session state written %s (from %s)", reason, site)


def _call_site() -> str:
    frame = inspect.currentframe()
    while frame is not None and frame.f_code.co_filename == __file__:
        frame = frame.f_back
    if frame is None:
        return "<unknown>"
    return f"{frame.f_code.co_filename}:{frame.f_lineno}"
