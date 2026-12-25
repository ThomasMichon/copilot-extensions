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


def is_stateless_native_pre(kind: str, payload: object) -> bool:
    """Whether a preToolUse request uses stateless native policy evaluation."""
    metadata = payload.get("_agentWorktrees") if isinstance(payload, dict) else None
    return (
        kind == "preToolUse"
        and isinstance(metadata, dict)
        and type(metadata.get("nativePolicy")) is int
        and metadata["nativePolicy"] == 1
    )


def check_stateless_admission(
    kind: str, deadline: float, lifecycle_priority: Any, *,
    should_yield: Callable[[str, Any], bool],
) -> None:
    """Enforce deadline and lifecycle priority without taking the sweep lock."""
    if deadline - time.time() <= 0:
        raise HookUnavailable("deadline-expired")
    if should_yield(kind, lifecycle_priority):
        raise HookUnavailable("lifecycle-priority")


def try_stateless_native_pre(
    kind: str,
    payload: dict[str, Any],
    deadline: float,
    lifecycle_priority: Any,
    *,
    should_yield: Callable[[str, Any], bool],
    recheck: Callable[[], object],
    decide: Callable[[], dict[str, Any] | None],
) -> tuple[bool, dict[str, Any] | None]:
    """Run stateless native preToolUse without taking the monitor sweep lock."""
    if not is_stateless_native_pre(kind, payload):
        return False, None
    check_stateless_admission(kind, deadline, lifecycle_priority, should_yield=should_yield)
    recheck()
    return True, decide()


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


def unadmitted_reply(kind: str, payload: object) -> dict[str, Any]:
    """Reply for an event that this monitor's own membership check did not admit."""
    metadata = payload.get("_agentWorktrees") if isinstance(payload, dict) else None
    if kind == "preToolUse" and isinstance(metadata, dict) and "policyRevision" in metadata:
        # The resident caller admitted this session itself; an empty reply here would
        # let it skip guards that were evaluated nowhere, so refuse and let it fall back.
        raise HookUnavailable("session-not-admitted")
    return {}
