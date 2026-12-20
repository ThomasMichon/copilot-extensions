"""Transient deadline shared by creation's Git and credential acquisitions."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

NETWORK_HARD_TIMEOUT = 300.0
NETWORK_SOFT_TIMEOUT = 30.0

_deadline: ContextVar[float | None] = ContextVar("git_acquisition_deadline", default=None)
_no_replace_objects: ContextVar[bool] = ContextVar("git_no_replace_objects", default=False)


@contextmanager
def acquisition_budget(deadline: float, *, no_replace_objects: bool = False) -> Iterator[None]:
    outer = _deadline.get()
    outer_no_replace = _no_replace_objects.get()
    token = _deadline.set(deadline if outer is None else min(outer, deadline))
    replace_token = _no_replace_objects.set(outer_no_replace or no_replace_objects)
    try:
        yield
    finally:
        _no_replace_objects.reset(replace_token)
        _deadline.reset(token)


def is_active() -> bool:
    return _deadline.get() is not None


def no_replace_objects() -> bool:
    return _no_replace_objects.get()


def git_prefix(args: tuple[str, ...]) -> list[str]:
    return ["--no-replace-objects"] if _no_replace_objects.get() and "--no-replace-objects" not in args else []


def effective_kill_tree(kill_tree: bool, *, capture: bool, timeout: float | None) -> bool:
    return kill_tree or (capture and timeout is not None and _deadline.get() is not None)


def remaining_timeout(timeout: float | None) -> float | None:
    deadline = _deadline.get()
    if deadline is None:
        return timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("worktree source preparation exceeded its fetch deadline")
    return remaining if timeout is None else min(timeout, remaining)
