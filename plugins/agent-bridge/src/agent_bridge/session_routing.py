"""Route each per-session manager operation through that session's owner.

Design: ``efforts/active/installation-independent-sessions/session-owner.md``
(3.3 and R3b). :func:`routed` wraps a ``SessionManager`` entrypoint that acts
on one session -- start, submit, interrupt, end, resync, resume and handoff --
so a call sends a command to the session's
:class:`~agent_bridge.session_owner.owner.SessionOwner` and awaits its reply;
the owner runs the method's body as one step, so no two of them interleave on
a session. :func:`route` does the same for part of a method: a Stop records
its refusals and durable stop request in the caller and routes its teardown.

The same body runs inline, as part of the caller, when the caller is already
that session's step (an operation calling another on its own session), or
when it holds the session's lifecycle or turn-start lock: such a caller is an
entrypoint not routed yet, and a step queued behind it would wait for a lock
it holds. Until a launch is an owner effect, an Interrupt, and an End of a
remote ACP session, run beside a launch-carrying step with nothing queued
behind it, as they did before routing.

A caller cancelled while its command runs cancels the step and waits for its
cleanup, as if it had run the body itself. A command a Stop or End superseded
or preempted fails with :class:`OperationStopped`, and one sent after shutdown
began with ``DaemonDrainingError``.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import logging
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from typing import TYPE_CHECKING, Any, TypeVar, cast

from .session_launch_lock import bounded, detached_context, end_preempts_reconnect
from .session_owner.context import acting_task
from .session_owner.messages import SWEPT, Command, CommandKind, CommandRefused, Message
from .session_owner.owner import SHUTTING_DOWN, SessionOwner, current_owner, step_preemptible
from .session_owner.registry import OwnerRegistry
from .turn_admission import TeardownRacedError

if TYPE_CHECKING:
    from .session_manager import Session, SessionManager

__all__ = [
    "CommandKind", "OperationStopped", "bounded", "preempting", "route", "routed", "routed_start",
]

log = logging.getLogger(__name__)

_F = TypeVar("_F", bound=Callable[..., Awaitable[Any]])
_T = TypeVar("_T")


class OperationStopped(TeardownRacedError):
    """A Stop or End superseded or preempted this operation; the routes answer 409."""


async def preempting(operation: Awaitable[_T]) -> _T:
    """Await a launch ``operation`` as a region a Stop, End or Shutdown may preempt.

    Only where the running step is a swept one (Start, Submit, Resync, Resume
    or Handoff) that may be preempted
    (:func:`~agent_bridge.session_owner.owner.step_preemptible`); elsewhere it
    is a plain await. The operation's own cleanup must finish
    through a cancellation (S6a-1's held cleanup), and nothing it awaits may
    be bounded by ``asyncio.wait_for``: use ``bounded``/``deadline_scope``.
    """
    try:
        with step_preemptible():
            return await operation
    finally:
        _close_unstarted(operation)


def _close_unstarted(operation: object) -> None:
    """Close a coroutine refused before it started, and the coroutines it was given.

    A wrapper such as ``bounded(start_client(...))`` holds its argument
    unawaited; closing only the wrapper would leave that argument to warn
    "never awaited" when collected.
    """
    if not inspect.iscoroutine(operation):
        return
    if inspect.getcoroutinestate(operation) == inspect.CORO_CREATED:
        for value in operation.cr_frame.f_locals.values():
            _close_unstarted(value)
    operation.close()


def _holds_session_lock(session: Any) -> bool:
    for name in ("_lifecycle_lock", "_turn_start_lock"):
        held = getattr(getattr(session, name, None), "held_in_context", None)
        if callable(held) and held():
            return True
    return False


async def _send(manager: Any, key: str, kind: CommandKind, body: Callable[[], Any]) -> Any:
    from .session_manager import DaemonDrainingError

    command = Command(kind, payload=body, context=contextvars.copy_context(), origin=acting_task())
    try:
        return await manager._owners().call(key, command, forward_cancel=True)
    except CommandRefused as exc:
        if exc.reason == SHUTTING_DOWN:
            raise DaemonDrainingError("session") from exc
        if kind is CommandKind.SUBMIT:
            # The wording clients already parse as a proven refusal: the prompt was not sent.
            raise OperationStopped(f"Session {key} is {exc.reason}, not idle") from exc
        raise OperationStopped(f"{kind.value} of session {key} stopped: {exc.reason}") from exc


def _runs_inline(manager: Any, key: str) -> bool:
    owner = manager._owners().peek(key)
    if owner is not None and current_owner() is owner and owner.runs_here():
        return True
    return _holds_session_lock(manager._sessions.get(key))


_LAUNCHING = frozenset(kind.value for kind in SWEPT)


def _beside_launch(manager: Any, key: str) -> bool:
    """Whether an Interrupt would wait only for a running launch-carrying step.

    That is a Start, Submit, Resync, Resume or Handoff step with nothing queued
    behind it; such a step may hold the session for a whole launch, an implicit
    resume's among them. The Interrupt is decided against it at once instead,
    as before routing: its teardown fence refuses the admission under way, so
    that prompt is never written, and the launch continues. A command queued
    behind the step keeps the Interrupt behind it, so the Interrupt never
    overtakes a Submit it may target.
    """
    owner = manager._owners().peek(key)
    if owner is None or owner.exited is not None:
        return False
    snapshot = owner.snapshot()
    step = snapshot.step
    return step is not None and snapshot.inbox_depth == 0 and step[0] in _LAUNCHING


def _runs_beside(manager: Any, key: str, kind: CommandKind) -> bool:
    if kind is CommandKind.INTERRUPT:
        return _beside_launch(manager, key)
    if kind is CommandKind.END:
        # As before routing, an end of a remote ACP session does not wait out
        # its reconnect: the reconnect fails as ended once the end commits.
        return end_preempts_reconnect(manager._sessions.get(key)) and _beside_launch(manager, key)
    return False


_GONE_IS_DONE = frozenset({CommandKind.STOP, CommandKind.END})


async def route(
    manager: Any, key: str, kind: CommandKind, body: Callable[[], Awaitable[_T]],
    *, entry: Any = None,
) -> _T | None:
    """Run ``body()`` as a step of session ``key``'s owner, as :func:`routed` does.

    ``entry`` is the session a Stop or End caller found: if an earlier command
    removed or replaced it before the step runs, the step does nothing and
    returns None, as the unrouted methods did when their identity recheck
    under the session lock failed.
    """
    if _runs_beside(manager, key, kind) or _runs_inline(manager, key):
        return await body()

    async def step() -> _T | None:
        if entry is not None and manager._sessions.get(key) is not entry:
            return None
        return await body()

    return cast("_T | None", await _send(manager, key, kind, step))


def routed(kind: CommandKind) -> Callable[[_F], _F]:
    """Run the decorated ``method(self, session_id, ...)`` as a step of that session's owner.

    See :func:`route`; a Stop or End passes the session registered when it was sent.
    """

    def decorate(method: _F) -> _F:
        @functools.wraps(method)
        async def wrapper(self: Any, session_id: str, *args: Any, **kwargs: Any) -> Any:
            key = self._resolve_ref(session_id) or session_id
            entry = self._sessions.get(key) if kind in _GONE_IS_DONE else None
            return await route(
                self, key, kind, lambda: method(self, session_id, *args, **kwargs), entry=entry,
            )

        return cast("_F", wrapper)

    return decorate


def routed_start(method: _F) -> _F:
    """:func:`routed` for ``start_session``, keyed by the id it will register.

    The id is chosen before the command is sent (``creation_session_id``, else
    a fresh one) and passed to the body as ``_routed_session_id``.
    """

    @functools.wraps(method)
    async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        key = kwargs.get("creation_session_id") or str(uuid.uuid4())[:12]
        kwargs["_routed_session_id"] = key
        if _runs_inline(self, key):
            return await method(self, *args, **kwargs)
        return await _send(self, key, CommandKind.START, lambda: method(self, *args, **kwargs))

    return cast("_F", wrapper)


class _SessionRoutingMixin:
    """The manager's session owners."""

    _owner_registry: OwnerRegistry | None = None

    def _owners(self) -> OwnerRegistry:
        registry = self._owner_registry
        loop = asyncio.get_running_loop()
        if registry is None or (registry.loop is not None and registry.loop is not loop):
            # A manager reused on a new event loop (tests) starts a fresh registry.
            registry = self._owner_registry = OwnerRegistry(self._make_owner)
        return registry

    def _make_owner(self, session_id: str) -> SessionOwner:
        manager = cast("SessionManager", self)

        def describe() -> str:
            session = manager._sessions.get(session_id)
            return "absent" if session is None else session.status.value

        def on_failure(owner: SessionOwner, error: BaseException) -> None:
            log.error("Session owner %s failed: %s", owner.session_id, error)

        return SessionOwner(session_id, step=_run_step, describe=describe, on_failure=on_failure)

    async def shutdown_owners(self, timeout: float) -> list[SessionOwner]:
        """Shut every session owner down; return those still running after ``timeout``."""
        registry = self._owner_registry
        if registry is None or registry.loop is not asyncio.get_running_loop():
            return []
        return await registry.shutdown(timeout)

    def _note_wait_expired(self, session: Session, task: asyncio.Task[Any] | None, what: str) -> None:
        """Log a step's bounded wait on ``task`` that expired while ``task`` waited on this owner.

        Such a task sent a command that is queued behind the waiting step (3.3),
        so only the bound ended the wait.
        """
        registry = self._owner_registry
        owner = None if registry is None else registry.peek(session.session_id)
        if task is not None and not task.done() and owner is not None and owner.queued_from(task):
            log.warning(
                "Session %s %s gave up waiting for its turn task, which waits on a "
                "command queued behind it", session.session_id, what,
            )

    def _start_turn_task(self, session: Session, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """Start a turn's prompt task, as an effect of the session's owner when there is one.

        An effect keeps its owner from retiring while the turn runs, and admits
        the turn's session-state writes.
        """
        registry = self._owner_registry
        owner = None if registry is None else registry.peek(session.session_id)
        context, name = detached_context(), f"turn:{session.session_id}"
        if owner is not None and owner.exited is None and owner.loop is asyncio.get_running_loop() and (
            owner.runs_here() or owner.in_effect()
        ):
            return owner.start_effect("turn", coro, context=context, name=name)
        return context.run(asyncio.get_running_loop().create_task, coro, name=name)


async def _run_step(owner: SessionOwner, message: Message) -> Any:
    if isinstance(message, Command) and message.kind is not CommandKind.SHUTDOWN:
        return await message.payload()
    return None
