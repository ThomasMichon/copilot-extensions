"""Context-local project selection for concurrent resident observations."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_PROJECT: ContextVar[tuple[str | None] | None] = ContextVar(
    "agent_worktrees_project", default=None,
)


@contextmanager
def project_scope(name: str) -> Iterator[None]:
    token = _PROJECT.set((name,))
    try:
        yield
    finally:
        _PROJECT.reset(token)


def select_scoped(name: str | None) -> bool:
    if _PROJECT.get() is None:
        return False
    _PROJECT.set((name,))
    return True


def active_project(default: str | None) -> str | None:
    selected = _PROJECT.get()
    return default if selected is None else selected[0]
