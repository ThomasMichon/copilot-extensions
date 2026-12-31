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

Redacted operations run in their caller's task. While one runs, a record
that agent-procutil's helpers log with an exception keeps only a fresh,
argument-free instance of that exception's type, with no chain or traceback,
so a caller's handled exception cannot reach a log record through its
implicit context. An awaited task's stored failure is read, never raised
again, so a waiter's handled exception never chains onto an object asyncio
may still report.

Redaction changes only what an exit *says*: which exits raise and
cancellation are unchanged, a failing exit raises one event-loop step later
(see :func:`redacted_call`), and :class:`asyncio.CancelledError` (like any
other non-``Exception`` ``BaseException``) passes through as-is. With the
policy off, every helper here is the plain operation it wraps.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import logging
import os
import threading
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from typing import Any, NoReturn, TypeVar, cast

_T = TypeVar("_T")


class RedactedSSHConnectionError(ConnectionError):
    """An ssh-manager operation failed with its diagnostics withheld.

    Names only the failing ``stage`` and the original exception's type
    (``error_type``) and chains no cause; ``detail`` replaces the default
    message with caller-built text that is already value-free. An exit that
    withheld an exception records its class (no values) as ``original_type``,
    so an outer exit can still pass that type through (see :func:`redacted_call`).
    """

    original_type: type[Exception] | None = None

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


class LivePolicy:
    """A redaction policy read for its truth each time it is used.

    A per-host policy can turn on while an operation runs (another caller opts
    the host in); passed where a ``bool`` policy is accepted, every later log
    record, launch and exit follows it from then on.
    """

    __slots__ = ()

    def __bool__(self) -> bool:
        raise NotImplementedError


Policy = bool | LivePolicy


class _Either(LivePolicy):
    """On while either of two live policies is."""

    __slots__ = ("_first", "_second")

    def __init__(self, first: LivePolicy, second: LivePolicy) -> None:
        self._first, self._second = first, second

    def __bool__(self) -> bool:
        return bool(self._first) or bool(self._second)


def _scope_policy(outer: Policy, inner: Policy) -> Policy:
    """The third-party redactor's policy inside a call: on while the enclosing
    call's policy or this call's is, so a nested call never turns it off."""
    if not isinstance(inner, LivePolicy) or outer is True:
        return True
    return _Either(outer, inner) if isinstance(outer, LivePolicy) else inner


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
    return await redacted_call(True, stage, _called(body), passthrough=passthrough)


async def _called(factory: Callable[[], Awaitable[_T]]) -> _T:
    """Await ``factory()``, calling it only here.

    Passed to :func:`redacted_call` in place of the awaitable itself, so a
    factory that fails while it builds that awaitable fails inside the
    redacted exit, like any failure of the awaitable.
    """
    return await factory()


async def redacted_call(
    enabled: Policy,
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
    a fresh value-free instance (see :func:`_value_free_copy`) with no chain --
    including one an inner exit already withheld, whose recorded
    ``original_type`` is restored as a fresh, argument-free instance.

    A :class:`LivePolicy` that is off at entry is read again when the call
    fails, and by the third-party redactor while it runs, so a policy that
    turns on mid-call still makes the failure leave value-free.

    A coroutine runs in the caller's task, with third-party records it logs
    made value-free (see :class:`_ThirdPartyChainRedactor`). A future or task
    is awaited as ``await task`` would -- cancelling this waiter cancels it and
    still waits for it to settle -- but its stored failure is never raised
    here: raising it would chain whatever this frame's callers are handling
    onto that stored object, which asyncio may still report (a task still
    outstanding at runner shutdown) after this exit has left.

    A failing exit raises one event-loop step later, from the task's ordinary
    resume rather than from a throw into it, so no awaiting frame chains the
    exception it is handling onto the error; a cancellation delivered in that
    step leaves as the cancellation.
    """
    if not enabled and not isinstance(enabled, LivePolicy):
        return await awaitable
    if isinstance(awaitable, asyncio.Future):
        await _settle(awaitable)
        failure = None if awaitable.cancelled() else awaitable.exception()
        if not isinstance(failure, Exception) or not enabled:
            return cast(_T, awaitable.result())
        error = _exit_error(failure, stage, passthrough, redacted)
    else:
        _install_third_party_redactor()
        scope = _REDACTING.set(_scope_policy(_REDACTING.get(), enabled))
        try:
            return await awaitable
        except Exception as exc:  # noqa: BLE001 - re-raised value-free below
            if not enabled:
                raise
            error = _exit_error(exc, stage, passthrough, redacted)
        finally:
            _REDACTING.reset(scope)
    # A failure that reached this task through a throw (a failed future, a
    # cancellation) unwinds the rest of the way through that throw, and CPython
    # chains the handled exception of every awaiting frame that has one onto
    # whatever unwinds past it. Resuming once more raises the error through the
    # task's ordinary path instead.
    await asyncio.sleep(0)
    _raise_detached(error)


async def _settle(future: asyncio.Future[Any]) -> None:
    """Wait for ``future`` as ``await future`` would, without raising its outcome.

    Cancelling this waiter cancels ``future`` and keeps waiting for it to
    settle; one that had already finished leaves with the waiter's own
    cancellation, its outcome retrieved.
    """
    while not future.done():
        try:
            await asyncio.wait({future})
        except asyncio.CancelledError:
            if not future.cancel():
                if not future.cancelled():
                    future.exception()
                raise


# Set while a redacted operation runs in the current task (and inherited by the
# tasks and threads it starts); a live policy is read when a record is logged.
_REDACTING: contextvars.ContextVar[Policy] = contextvars.ContextVar(
    "ssh_manager_redacting", default=False,
)
_THIRD_PARTY_LOGGERS = ("agent-procutil",)


class _ThirdPartyChainRedactor(logging.Filter):
    """Keeps a third-party record's exception value-free under the policy.

    agent-procutil's Windows Job helpers log their own failures with
    ``exc_info``. Logged inside a caller's ``except`` block, that exception's
    implicit context is the caller's exception, which can carry secrets. While
    a redacted operation runs, such a record keeps only a fresh, argument-free
    instance of the logged exception's type, with no chain or traceback.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if _REDACTING.get() and record.exc_info and record.exc_info[1] is not None:
            value = record.exc_info[1]
            if isinstance(value, Exception):
                copy = _value_free_copy(value)
                record.exc_info = (type(copy), copy, None)
            else:
                record.exc_info = None
            record.exc_text = None
        return True


_THIRD_PARTY_REDACTOR: _ThirdPartyChainRedactor | None = None
_THIRD_PARTY_REDACTOR_LOCK = threading.Lock()


def _install_third_party_redactor() -> None:
    global _THIRD_PARTY_REDACTOR
    with _THIRD_PARTY_REDACTOR_LOCK:
        if _THIRD_PARTY_REDACTOR is None:
            _THIRD_PARTY_REDACTOR = _ThirdPartyChainRedactor()
            for name in _THIRD_PARTY_LOGGERS:
                logging.getLogger(name).addFilter(_THIRD_PARTY_REDACTOR)


def _exit_error(
    exc: Exception,
    stage: str,
    passthrough: tuple[type[Exception], ...],
    redacted: Callable[[str], RedactedSSHConnectionError] | None,
) -> Exception:
    """The value-free exception an exit raises in place of ``exc``."""
    if isinstance(exc, RedactedSSHConnectionError):
        original = exc.original_type
        if passthrough and original is not None and issubclass(original, passthrough):
            # An inner exit withheld a type this exit passes through.
            return _fresh_instance(original)
        if redacted is None:
            return exc._clone()
        error = redacted(exc.error_type)
    elif passthrough and isinstance(exc, passthrough):
        return _value_free_copy(exc)
    else:
        original = type(exc)
        error = (
            RedactedSSHConnectionError(stage, original.__name__) if redacted is None
            else redacted(original.__name__)
        )
    error.original_type = original
    return error


def _value_free_copy(exc: Exception) -> Exception:
    """A fresh instance of ``exc``'s type that carries none of its values.

    The original's arguments (a ``TimeoutError`` message, a reconnect gate's
    target, an incomplete read's partial bytes) and traceback stay behind; the
    copy keeps only what control flow needs.
    """
    if isinstance(exc, asyncio.IncompleteReadError):
        return asyncio.IncompleteReadError(b"", exc.expected)
    return _fresh_instance(type(exc))


def _fresh_instance(cls: type[Exception]) -> Exception:
    """An instance of ``cls`` built without arguments."""
    if issubclass(cls, asyncio.IncompleteReadError):
        return cls(b"", None)
    try:
        return cls()
    except TypeError:
        # A type whose constructor needs arguments: an argument-free instance.
        return cls.__new__(cls)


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
    """Run an async method through :func:`redacted_call`.

    The policy is the instance's ``_redact`` flag, read per call.
    """

    def decorate(
        method: Callable[..., Coroutine[Any, Any, _T]],
    ) -> Callable[..., Coroutine[Any, Any, _T]]:
        @functools.wraps(method)
        async def wrapper(self: Any, *args: Any, **kwargs: Any) -> _T:
            return await redacted_call(
                bool(getattr(self, "_redact", False)), stage,
                _called(functools.partial(method, self, *args, **kwargs)),
                passthrough=passthrough,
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
