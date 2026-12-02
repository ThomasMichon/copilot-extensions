"""Bounded shared-state admission for resident policy requests."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from .hook_ipc import HookUnavailable

ROSTER_MUTATIONS = frozenset({
    "postToolUse", "nativeToolMutation", "nativeToolBatchMutation",
    "shellToolMutation", "mixedToolBatchMutation", "sessionStart", "sessionEnd",
})


def acquire_policy_lock(
    kind: str, deadline: float, lock: Any, lifecycle_priority: Any, runway: float, *,
    timeout: Callable[[str, float], float], should_yield: Callable[[str, Any], bool],
) -> None:
    remaining = deadline - time.time()
    if remaining <= 0:
        raise HookUnavailable("deadline-expired")
    if should_yield(kind, lifecycle_priority):
        raise HookUnavailable("lifecycle-priority")
    if not lock.acquire(timeout=timeout(kind, remaining)):
        raise HookUnavailable("state-lock-busy")
    if kind == "sessionStart" and deadline - time.time() < runway:
        lock.release()
        raise HookUnavailable("lifecycle-runway")
