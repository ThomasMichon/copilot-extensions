"""The ``redact_diagnostics`` policy as :class:`ConnectionManager` applies it.

See :class:`ssh_manager.manager.ConnectionManager` for what the policy covers
and :mod:`ssh_manager.redaction` for how a failing exit is made value-free.
"""

from __future__ import annotations

import builtins
import functools
from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any, TypeVar, cast

from .redaction import RedactedSSHLaunchError, _called, redacted_call

if TYPE_CHECKING:
    from .manager import ConnectionManager

# Callers match on these types (a profile resolution failure, "no connection",
# a timeout), so under the policy they keep their type but leave value-free;
# every other failure leaves as a RedactedSSHConnectionError.
PASSTHROUGH: tuple[type[Exception], ...] = (RuntimeError, TimeoutError)
WITHHELD = "<redacted>"

_M = TypeVar("_M", bound=Callable[..., Coroutine[Any, Any, Any]])


def shown(redact: bool, value: object) -> object:
    """``value`` for a log record, or :data:`WITHHELD` under the policy."""
    return WITHHELD if redact else value


def launch_retryable(exc: ConnectionError) -> bool:
    """Whether a failed ControlMaster start may be retried.

    Only a ``ConnectionError`` is retried. A redacted launch failure is one
    whatever it withholds, so it is retried only when the withheld error was
    a builtin ``ConnectionError`` -- as it would have been without the policy.
    """
    if isinstance(exc, RedactedSSHLaunchError):
        original = getattr(builtins, exc.error_type, None)
        return isinstance(original, type) and issubclass(original, ConnectionError)
    return True


def policy_exit(stage: str) -> Callable[[_M], _M]:
    """Run a per-host ``ConnectionManager`` method under the policy.

    The policy is on when the manager or the call asks for it, and stays on
    for that host key from then on, whoever calls. The method receives the
    effective policy as ``redact_diagnostics``; with it off, the call is the
    plain method.
    """

    def decorate(method: _M) -> _M:
        @functools.wraps(method)
        async def wrapper(
            self: ConnectionManager, host: str, *args: Any,
            redact_diagnostics: bool = False, **kwargs: Any,
        ) -> Any:
            if redact_diagnostics or self._redact:
                self._redacted_hosts = self._redacted_hosts | {host}
            redact = self.redacts(host)
            return await redacted_call(
                redact, stage,
                _called(functools.partial(
                    method, self, host, *args, redact_diagnostics=redact, **kwargs,
                )),
                passthrough=PASSTHROUGH,
            )

        return cast(_M, wrapper)

    return decorate
