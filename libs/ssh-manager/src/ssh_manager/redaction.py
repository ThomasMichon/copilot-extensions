"""Value-free exception exits for the opt-in ``redact_diagnostics`` policy.

Under the policy, every exception leaving an ssh-manager boundary -- an
establish, settle or teardown, a proxy connection or its cleanup, a close --
is re-raised as a :class:`RedactedSSHConnectionError` naming only the stage
and the original exception's type, with its cause and context cut. The
original carries ssh stderr, proxy output, argv, destinations or a far
side's own text, so it must not reach ``str``, ``repr``, a chained
traceback, a log record or asyncio's "exception was never retrieved" report.
Every background task's outcome is retrieved and logged the same way.

Redaction changes only what an exit *says*: which exits raise, when they
raise and cancellation are unchanged, and :class:`asyncio.CancelledError`
(like any other non-``Exception`` ``BaseException``) passes through as-is.
With the policy off, every helper here is the plain operation it wraps.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, NoReturn, TypeVar

_T = TypeVar("_T")


class RedactedSSHConnectionError(ConnectionError):
    """An ssh-manager operation failed with its diagnostics withheld.

    Names only the failing ``stage`` and the original exception's type
    (``error_type``) and chains no cause; ``detail`` replaces the default
    message with caller-built text that is already value-free.
    """

    def __init__(self, stage: str, error_type: str, *, detail: str | None = None) -> None:
        super().__init__(detail or f"SSH {stage} failed ({error_type}); diagnostics withheld")
        self.stage = stage
        self.error_type = error_type

    def _clone(self) -> RedactedSSHConnectionError:
        # A fresh instance per exit: re-raising one shared instance from another
        # frame would rewrite its context with whatever that frame is handling.
        clone = type(self).__new__(type(self))
        clone.args = self.args
        clone.__dict__.update(self.__dict__)
        return clone


class RedactedSSHLaunchError(RedactedSSHConnectionError):
    """An SSH launch failed with its diagnostics withheld.

    Raised by :func:`ssh_manager.proxy.create_ssh_subprocess` under
    ``redact_diagnostics``: it names only the failing exception's type, never
    its message, the profile, destination, argv or any proxy/ssh output, and
    chains no cause.
    """

    def __init__(self, error_type: str) -> None:
        super().__init__("launch", error_type)


def describe(exc: BaseException) -> str:
    """Value-free text for ``exc``: a redacted error's own message, else its type."""
    if isinstance(exc, RedactedSSHConnectionError):
        return str(exc)
    return f"{type(exc).__name__}; diagnostics withheld"


def error_type_name(exc: BaseException) -> str:
    """The original type name of ``exc``, seen through a redacted wrapper."""
    if isinstance(exc, RedactedSSHConnectionError):
        return exc.error_type
    return type(exc).__name__


def redacted_body(
    enabled: bool,
    stage: str,
    coro: Coroutine[Any, Any, _T],
    *,
    passthrough: tuple[type[Exception], ...] = (),
) -> Coroutine[Any, Any, _T]:
    """``coro``, made value-free inside the task that will run it.

    Retrieving a background task's outcome does not stop every reporter:
    ``asyncio.run()`` reports the failure of any task still pending at
    shutdown, even after ``task.exception()`` was called. Under the policy a
    background task's body therefore leaves through :func:`redacted_call`
    itself, so the exception a task stores is already value-free. With the
    policy off, ``coro`` is returned as-is.
    """
    if not enabled:
        return coro
    return redacted_call(True, stage, coro, passthrough=passthrough)


async def redacted_call(
    enabled: bool,
    stage: str,
    awaitable: Awaitable[_T],
    *,
    passthrough: tuple[type[Exception], ...] = (),
    redacted: Callable[[str], RedactedSSHConnectionError] | None = None,
) -> _T:
    """Await ``awaitable``; under the policy, its failure leaves value-free.

    A failure becomes ``redacted(<its type name>)`` (by default a
    :class:`RedactedSSHConnectionError` for ``stage``); an already-redacted
    error leaves as a fresh copy, or as ``redacted(<its error_type>)`` when a
    ``redacted`` factory fixes the exit's type. ``passthrough`` types carry
    control flow their callers match on, so they keep their type, but leave as
    a fresh value-free instance (see :func:`_value_free_copy`) with no chain.
    """
    if not enabled:
        return await awaitable
    error: Exception
    try:
        return await awaitable
    except RedactedSSHConnectionError as exc:
        error = exc._clone() if redacted is None else redacted(exc.error_type)
    except passthrough as exc:
        error = _value_free_copy(exc)
    except Exception as exc:  # noqa: BLE001 - re-raised value-free below
        error = (
            redacted(type(exc).__name__) if redacted is not None
            else RedactedSSHConnectionError(stage, type(exc).__name__)
        )
    _raise_detached(error)


def _value_free_copy(exc: Exception) -> Exception:
    """A fresh instance of ``exc``'s type that carries none of its values.

    The original's arguments (a ``TimeoutError`` message, a reconnect gate's
    target, an incomplete read's partial bytes) and traceback stay behind; the
    copy keeps only what control flow needs.
    """
    if isinstance(exc, asyncio.IncompleteReadError):
        return asyncio.IncompleteReadError(b"", exc.expected)
    try:
        return type(exc)()
    except TypeError:
        # A type whose constructor needs arguments: an argument-free instance.
        return type(exc).__new__(type(exc))


def _raise_detached(error: Exception) -> NoReturn:
    """Raise ``error`` with no cause or context, even inside a caller's handler.

    A plain ``raise`` attaches whatever exception the calling frames are
    handling as ``__context__``; clearing it after the raise and re-raising
    bare (which never re-chains) keeps a caller's secret-bearing exception out
    of the withheld error's chain.
    """
    try:
        raise error
    except Exception:
        error.__cause__ = None
        error.__context__ = None
        error.__suppress_context__ = True
        raise


def redacted_exit(
    stage: str, *, passthrough: tuple[type[Exception], ...] = (),
) -> Callable[
    [Callable[..., Coroutine[Any, Any, _T]]], Callable[..., Coroutine[Any, Any, _T]]
]:
    """Route an async method's exit through :func:`redacted_call`.

    The policy is the instance's ``_redact`` flag, read per call.
    """

    def decorate(
        method: Callable[..., Coroutine[Any, Any, _T]],
    ) -> Callable[..., Coroutine[Any, Any, _T]]:
        @functools.wraps(method)
        async def wrapper(self: Any, *args: Any, **kwargs: Any) -> _T:
            return await redacted_call(
                bool(getattr(self, "_redact", False)), stage,
                method(self, *args, **kwargs), passthrough=passthrough,
            )

        return wrapper

    return decorate


def retrieve_outcome(
    stage: str, logger: logging.Logger,
) -> Callable[[asyncio.Future[Any]], None]:
    """A done-callback that retrieves a task's outcome and logs it value-free.

    Retrieval stops asyncio from reporting the raw exception (message and
    traceback) as "never retrieved" when the task is collected.
    """

    def done(task: asyncio.Future[Any]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            return
        if isinstance(exc, RedactedSSHConnectionError) and exc.stage == stage:
            # Redacted by its own task body: name the original type once.
            logger.warning("SSH %s failed: %s; diagnostics withheld", stage, exc.error_type)
        else:
            logger.warning("SSH %s failed: %s", stage, describe(exc))

    return done


async def await_task(
    enabled: bool,
    stage: str,
    task: asyncio.Future[_T],
    logger: logging.Logger,
    *,
    passthrough: tuple[type[Exception], ...] = (),
) -> _T:
    """``await asyncio.shield(task)``, with a value-free exit under the policy.

    The task keeps running if this waiter is cancelled, as with ``shield``;
    under the policy its eventual outcome is then retrieved and logged
    value-free instead of being reported raw by asyncio.
    """
    if not enabled:
        return await asyncio.shield(task)
    try:
        await asyncio.wait({task})
    except asyncio.CancelledError:
        task.add_done_callback(retrieve_outcome(stage, logger))
        raise
    return await redacted_call(True, stage, task, passthrough=passthrough)
