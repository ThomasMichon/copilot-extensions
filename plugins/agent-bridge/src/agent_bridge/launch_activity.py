"""Count session launches that are still in progress.

A create or resume can spend a long time (worktree resolve, plugin
preparation, a slow Copilot start) before the session is registered with the
manager. Idle shutdown and self-retire use :func:`in_flight` so they never
stop the daemon in the middle of such a launch.
"""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

_ATTR = "_launches_in_flight"

_F = TypeVar("_F", bound=Callable[..., Awaitable[Any]])


def tracked(method: _F) -> _F:
    """Mark ``self`` as busy for the whole duration of an async launch method."""

    @functools.wraps(method)
    async def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        setattr(self, _ATTR, getattr(self, _ATTR, 0) + 1)
        try:
            return await method(self, *args, **kwargs)
        finally:
            setattr(self, _ATTR, max(0, getattr(self, _ATTR, 1) - 1))

    return wrapper  # type: ignore[return-value]


def in_flight(manager: Any) -> int:
    """Number of launches currently running on ``manager``."""
    value = getattr(manager, _ATTR, 0)
    return value if isinstance(value, int) else 0
