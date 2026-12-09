"""Named interleaving checkpoints for lifecycle operations.

A checkpoint marks a point where one session operation can be paused while
another runs. Production installs no hook, so ``await checkpoint(...)`` returns
without yielding to the event loop and behaviour is unchanged. A test installs
a hook to pause at a named point, run another operation, then release it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

Hook = Callable[[str, dict[str, Any]], Awaitable[None]]

_hook: Hook | None = None


async def checkpoint(name: str, **context: Any) -> None:
    """Await the installed hook at ``name``; without one, never yield."""
    hook = _hook
    if hook is not None:
        await hook(name, context)


def install(hook: Hook) -> Callable[[], None]:
    """Install ``hook`` for every checkpoint and return its uninstaller."""
    global _hook
    if _hook is not None:
        raise RuntimeError("a checkpoint hook is already installed")
    _hook = hook

    def uninstall() -> None:
        global _hook
        if _hook is hook:
            _hook = None

    return uninstall
