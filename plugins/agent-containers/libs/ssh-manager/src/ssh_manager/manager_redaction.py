"""The ``redact_diagnostics`` policy as :class:`ConnectionManager` applies it.

See :class:`ssh_manager.manager.ConnectionManager` for what the policy covers
and :mod:`ssh_manager.redaction` for how a failing exit is made value-free.
"""

from __future__ import annotations

import asyncio
import builtins
import functools
from collections.abc import Awaitable, Callable, Coroutine
from types import TracebackType
from typing import TYPE_CHECKING, Any, TypeVar, cast

from .redaction import (
    LivePolicy,
    Policy,
    RedactedSSHLaunchError,
    _called,
    redacted_call,
)

if TYPE_CHECKING:
    from .dial_log import Dial
    from .manager import ConnectionManager

# Callers match on these types (a profile resolution failure, "no connection",
# a timeout), so under the policy they keep their type but leave value-free;
# every other failure leaves as a RedactedSSHConnectionError.
PASSTHROUGH: tuple[type[Exception], ...] = (RuntimeError, TimeoutError)
WITHHELD = "<redacted>"
# A process termination's failure keeps its own type (callers branch on it),
# but under the policy leaves as a fresh value-free instance with no chain.
_TERMINATION = "process termination"
_TERMINATION_TYPES: tuple[type[Exception], ...] = (Exception,)

_M = TypeVar("_M", bound=Callable[..., Coroutine[Any, Any, Any]])


def shown(redact: Policy, value: object) -> object:
    """``value`` for a log record, or :data:`WITHHELD` under the policy (read now)."""
    return WITHHELD if redact else value


class HostPolicy(LivePolicy):
    """The effective policy for one host key, read each time it is used.

    The policy only ever turns on for a host key, so a diagnostic, launch or
    exit that reads it after another caller opts the host in is value-free;
    ``floor`` (itself read live) keeps it on regardless.
    """

    __slots__ = ("_floor", "_host", "_manager")

    def __init__(self, manager: ConnectionManager, host: str, floor: Policy = False) -> None:
        self._manager, self._host, self._floor = manager, host, floor

    def __bool__(self) -> bool:
        return bool(self._floor) or self._manager.redacts(self._host)


class PolicyDial:
    """One dial-log attempt, as :class:`~ssh_manager.dial_log.Dial` records it,
    unless the policy -- read as the attempt ends -- is on: a redacted attempt's
    entry would name its target and failure."""

    def __init__(self, redact: Policy, target: str, kind: str, *, attempt: int, account: str) -> None:
        from .dial_log import Dial

        self._redact, self._dial = redact, Dial(target, kind, attempt=attempt, account=account)

    def __enter__(self) -> Dial:
        return self._dial.__enter__()

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None,
    ) -> bool:
        if self._redact:
            return False
        return self._dial.__exit__(exc_type, exc, tb)


def launch_retryable(exc: ConnectionError) -> bool:
    """Whether a failed ControlMaster start may be retried.

    Only a ``ConnectionError`` is retried. A redacted launch failure is one
    whatever it withholds, so it is retried only when the withheld error (its
    recorded ``original_type``, else the builtin its ``error_type`` names) was
    a ``ConnectionError`` -- as it would have been without the policy.
    """
    if isinstance(exc, RedactedSSHLaunchError):
        original = exc.original_type or getattr(builtins, exc.error_type, None)
        return isinstance(original, type) and issubclass(original, ConnectionError)
    return True


def policy_exit(stage: str) -> Callable[[_M], _M]:
    """Run a per-host ``ConnectionManager`` method under the policy.

    The policy is on when the manager or the call asks for it, and stays on
    for that host key from then on, whoever calls. The method receives the
    effective policy as ``redact_diagnostics`` -- a :class:`HostPolicy`, so a
    call already running when another caller opts the host in redacts every
    later log record, launch and exit; with it off throughout, the call is the
    plain method. A launch already running keeps the mode it started with.
    """

    def decorate(method: _M) -> _M:
        @functools.wraps(method)
        async def wrapper(
            self: ConnectionManager, host: str, *args: Any,
            redact_diagnostics: Policy = False, **kwargs: Any,
        ) -> Any:
            if redact_diagnostics or self._redact:
                self._redacted_hosts = self._redacted_hosts | {host}
            redact = HostPolicy(self, host)
            return await redacted_call(
                redact, stage,
                _called(functools.partial(
                    method, self, host, *args, redact_diagnostics=redact, **kwargs,
                )),
                passthrough=PASSTHROUGH,
            )

        return cast(_M, wrapper)

    return decorate


async def terminate_to_completion(
    terminate: Callable[[], Awaitable[None]], redact: Policy = False,
) -> None:
    """Run ``terminate()`` to completion in its own task, then leave as it did.

    Cancelling this caller (once or repeatedly) never interrupts the
    termination; the cancellation is raised once it ends, after any failure
    of its own. Under the policy -- read live, when each exit fails -- that
    task's body leaves value-free, so the failure it stores carries nothing
    even when ``asyncio.run()`` reports the task (still pending at shutdown)
    on its own; and this caller reads that failure without raising the
    stored object, which would chain the error the caller is handling (an
    exec's, say) onto what the runner then reports.
    """
    cleanup = asyncio.ensure_future(_terminate_value_free(terminate, redact))
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.wait({cleanup})
        except asyncio.CancelledError:
            cancelled = True
    await redacted_call(redact, _TERMINATION, cleanup, passthrough=_TERMINATION_TYPES)
    if cancelled:
        raise asyncio.CancelledError


async def _terminate_value_free(terminate: Callable[[], Awaitable[None]], redact: Policy) -> None:
    await redacted_call(redact, _TERMINATION, _called(terminate), passthrough=_TERMINATION_TYPES)
