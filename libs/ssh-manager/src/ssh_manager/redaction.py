"""Value-free exception exits for the opt-in ``redact_diagnostics`` policy.

Under the policy, every exception leaving an ssh-manager boundary -- an
establish, settle or teardown, a proxy connection or its cleanup, a close --
is re-raised as a :class:`RedactedSSHConnectionError` naming only the stage
and the original exception's type, with its cause and context cut. The
original carries ssh stderr, proxy output, argv, destinations or a far
side's own text, so it must not reach ``str``, ``repr``, a chained
traceback, a log record or asyncio's "exception was never retrieved" report.
Every background task's outcome is retrieved and logged the same way, and
:func:`withheld_launch_program` keeps a launched program out of asyncio's
debug-mode launch records.

Redaction changes only what an exit *says*: which exits raise, when they
raise and cancellation are unchanged, and :class:`asyncio.CancelledError`
(like any other non-``Exception`` ``BaseException``) passes through as-is.
With the policy off, every helper here is the plain operation it wraps.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import threading
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from typing import Any, NoReturn, TypeVar, cast

_T = TypeVar("_T")
_log = logging.getLogger("ssh-manager")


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
    body: Callable[[], Coroutine[Any, Any, _T]],
    *,
    passthrough: tuple[type[Exception], ...] = (),
) -> Coroutine[Any, Any, _T]:
    """The coroutine ``body()``, made value-free inside the task that runs it.

    Retrieving a background task's outcome does not stop every reporter:
    ``asyncio.run()`` reports the failure of any task still pending at
    shutdown, even after ``task.exception()`` was called. Under the policy a
    background task's body therefore leaves through :func:`redacted_call`
    itself, so the exception a task stores is already value-free. ``body`` is
    called only once the task starts, so a task cancelled before its first
    step leaves no unawaited inner coroutine behind. With the policy off,
    ``body()`` is returned as-is.
    """
    if not enabled:
        return body()
    return _redacted_task_body(stage, body, passthrough)


async def _redacted_task_body(
    stage: str,
    body: Callable[[], Coroutine[Any, Any, _T]],
    passthrough: tuple[type[Exception], ...],
) -> _T:
    return await redacted_call(True, stage, body(), passthrough=passthrough)


async def isolated_call(
    enabled: bool,
    stage: str,
    body: Callable[[], Coroutine[Any, Any, _T]],
    *,
    passthrough: tuple[type[Exception], ...] = (),
    redacted: Callable[[str], RedactedSSHConnectionError] | None = None,
    unclaimed: Callable[[_T], Awaitable[None]] | None = None,
) -> _T:
    """``await body()``; under the policy, in its own task with a value-free exit.

    A coroutine awaited in the caller's task treats the exception the caller
    is handling as the implicit context of anything raised inside it, and
    agent-procutil logs some of those failures (Job assignment, resume and
    close) with their traceback. Under the policy the body therefore runs in a
    fresh task, which starts with no handled exception; cancelling the caller
    cancels that task. With the policy off this is ``await body()``.

    A body run in the caller's own task hands its result straight to the
    caller's frame. In its own task it can finish just as the caller is
    cancelled, leaving a result nobody received: ``unclaimed`` (for example
    retiring a launched process) is then awaited on that result before the
    cancellation propagates.
    """
    if not enabled:
        return await body()
    task = asyncio.ensure_future(_redacted_task_body(stage, body, passthrough))
    # Wait, then read the finished task, rather than ``await task``: a failure
    # delivered by awaiting a pending task is thrown back up the awaiting
    # coroutines, and CPython chains each frame's handled exception onto it as
    # it passes. Waking from wait() resumes normally. Cancelling the caller
    # cancels the task and still waits for it to settle, as ``await task`` does.
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            if not task.cancel():
                # Already finished: as with ``await task``, the caller's own
                # cancellation wins and the outcome, already value-free, is
                # dropped -- a successful one only once ``unclaimed`` retired it.
                await _retire_unclaimed(stage, task, unclaimed)
                raise
    return await redacted_call(
        True, stage, task, passthrough=passthrough, redacted=redacted,
    )


_RETIREMENTS: set[asyncio.Future[None]] = set()


async def _retire_unclaimed(
    stage: str,
    task: asyncio.Future[_T],
    unclaimed: Callable[[_T], Awaitable[None]] | None,
) -> None:
    """Retire ``task``'s successful result, which its cancelled caller never got.

    The retirement runs in its own task with a value-free exit, so a further
    cancellation of the caller leaves it running; its outcome is then
    retrieved and logged value-free.
    """
    if task.cancelled() or task.exception() is not None or unclaimed is None:
        return
    result = task.result()
    retire_stage = f"{stage} retirement"
    retirement = asyncio.ensure_future(
        _redacted_task_body(retire_stage, functools.partial(_retire, unclaimed, result), ()),
    )
    _RETIREMENTS.add(retirement)
    retirement.add_done_callback(_RETIREMENTS.discard)
    retirement.add_done_callback(retrieve_outcome(retire_stage, _log))
    await asyncio.wait({retirement})


async def _retire(unclaimed: Callable[[_T], Awaitable[None]], result: _T) -> None:
    await unclaimed(result)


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
    if isinstance(awaitable, asyncio.Future) and awaitable.done():
        # Inspect a finished future without raising its stored exception:
        # raising it here would chain whatever this frame's callers are
        # handling onto that stored object, which asyncio may still report
        # (an outstanding task at shutdown) after this exit has left.
        failure = None if awaitable.cancelled() else awaitable.exception()
        if not isinstance(failure, Exception):
            return cast(_T, awaitable.result())
        _raise_detached(_exit_error(failure, stage, passthrough, redacted))
    try:
        return await awaitable
    except Exception as exc:  # noqa: BLE001 - re-raised value-free below
        error = _exit_error(exc, stage, passthrough, redacted)
    _raise_detached(error)


def _exit_error(
    exc: Exception,
    stage: str,
    passthrough: tuple[type[Exception], ...],
    redacted: Callable[[str], RedactedSSHConnectionError] | None,
) -> Exception:
    """The value-free exception an exit raises in place of ``exc``."""
    if isinstance(exc, RedactedSSHConnectionError):
        return exc._clone() if redacted is None else redacted(exc.error_type)
    if passthrough and isinstance(exc, passthrough):
        return _value_free_copy(exc)
    if redacted is not None:
        return redacted(type(exc).__name__)
    return RedactedSSHConnectionError(stage, type(exc).__name__)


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
    """Run an async method through :func:`isolated_call`.

    The policy is the instance's ``_redact`` flag, read per call.
    """

    def decorate(
        method: Callable[..., Coroutine[Any, Any, _T]],
    ) -> Callable[..., Coroutine[Any, Any, _T]]:
        @functools.wraps(method)
        async def wrapper(self: Any, *args: Any, **kwargs: Any) -> _T:
            return await isolated_call(
                bool(getattr(self, "_redact", False)), stage,
                functools.partial(method, self, *args, **kwargs), passthrough=passthrough,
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


_WITHHELD_PROGRAM = "<redacted>"


class _LaunchProgramRedactor(logging.Filter):
    """Rewrites ``asyncio`` records naming a program launched under the policy.

    With loop debugging on, asyncio logs ``execute program '<path>'`` for every
    subprocess it starts. Only a record whose text contains a program being
    launched under the policy at that moment is rewritten, each span naming
    one (quotes included) replaced by ``<redacted>``; every other record
    passes through unchanged.
    """

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._held: dict[str, int] = {}

    def hold(self, program: str) -> None:
        with self._lock:
            self._held[program] = self._held.get(program, 0) + 1

    def release(self, program: str) -> None:
        with self._lock:
            remaining = self._held.get(program, 0) - 1
            if remaining > 0:
                self._held[program] = remaining
            else:
                self._held.pop(program, None)

    def filter(self, record: logging.LogRecord) -> bool:
        with self._lock:
            programs = tuple(self._held)
        if not programs:
            return True
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - a malformed record is left to its handler
            return True
        rewritten = _withhold_spans(message, programs)
        if rewritten != message:
            record.msg = rewritten
            record.args = None
        return True


def _withhold_spans(message: str, programs: tuple[str, ...]) -> str:
    """``message`` with every span naming a held program replaced once.

    Every occurrence of each program, quoted (``repr``) or bare, is located in
    the original text first and overlapping spans are merged, so one held
    program that is part of another can never leave a partly rewritten,
    still-readable remainder.
    """
    spans: list[tuple[int, int]] = []
    for form in {text for program in programs for text in (repr(program), program)}:
        start = message.find(form)
        while start != -1:
            spans.append((start, start + len(form)))
            start = message.find(form, start + 1)
    if not spans:
        return message
    spans.sort()
    merged: list[list[int]] = []
    for start, end in spans:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    parts: list[str] = []
    position = 0
    for start, end in merged:
        parts.extend((message[position:start], _WITHHELD_PROGRAM))
        position = end
    parts.append(message[position:])
    return "".join(parts)


_LAUNCH_REDACTOR: _LaunchProgramRedactor | None = None
_LAUNCH_REDACTOR_LOCK = threading.Lock()


def _launch_redactor() -> _LaunchProgramRedactor:
    global _LAUNCH_REDACTOR
    with _LAUNCH_REDACTOR_LOCK:
        if _LAUNCH_REDACTOR is None:
            _LAUNCH_REDACTOR = _LaunchProgramRedactor()
            logging.getLogger("asyncio").addFilter(_LAUNCH_REDACTOR)
        return _LAUNCH_REDACTOR


@contextlib.contextmanager
def withheld_launch_program(enabled: bool, program: object) -> Iterator[None]:
    """Under the policy, keep ``program`` out of asyncio's launch records.

    Wrap a subprocess launch whose executable is ``program``: while it runs,
    asyncio's debug-mode launch records show ``<redacted>`` in its place.
    With the policy off this does nothing.
    """
    text = os.fspath(program) if isinstance(program, (str, os.PathLike)) else None
    if not enabled or not isinstance(text, str) or not text:
        yield
        return
    redactor = _launch_redactor()
    redactor.hold(text)
    try:
        yield
    finally:
        redactor.release(text)
