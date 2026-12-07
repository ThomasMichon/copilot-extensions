"""Git timeouts for checkout hydration.

Whole-checkout steps scale with the file count: removing or materializing a
checkout of ~250k files takes minutes on ordinary disks, so they use a longer,
configurable timeout than ordinary metadata steps.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

GIT_TIMEOUT = 60.0
TREE_GIT_TIMEOUT = 1800.0
TREE_TIMEOUT_KEY = "git_timeout_seconds"
TREE_TIMEOUT_ENV = "AGENT_WORKTREES_HYDRATION_GIT_TIMEOUT"
_TREE_COMMANDS = (("worktree", "remove"), ("worktree", "add"), ("reset",), ("status",))
_tree_timeout: ContextVar[float | None] = ContextVar("checkout_hydration_tree_timeout", default=None)


def _positive_seconds(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def tree_timeout(repo_name: str | None) -> float:
    """Timeout for whole-checkout git steps: env override, then project config, then the default."""
    from .checkout_hydration_auto import policy_section

    return (
        _positive_seconds(os.environ.get(TREE_TIMEOUT_ENV))
        or _positive_seconds(policy_section(repo_name).get(TREE_TIMEOUT_KEY))
        or TREE_GIT_TIMEOUT
    )


def timeout_for(args: tuple[str, ...]) -> float:
    if any(args[:len(command)] == command for command in _TREE_COMMANDS):
        return _tree_timeout.get() or tree_timeout(None)
    return GIT_TIMEOUT


@contextmanager
def scoped(repo_name: str | None) -> Iterator[None]:
    """Resolve the whole-checkout timeout once for the duration of one locked operation."""
    scope = _tree_timeout.set(tree_timeout(repo_name))
    try:
        yield
    finally:
        _tree_timeout.reset(scope)
