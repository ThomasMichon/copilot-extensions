"""Optional command binding for checkout-sensitive committed configuration reads."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_COMMAND: ContextVar[Path | None] = ContextVar("committed_config_git", default=None)
_COMMITTED_ONLY: ContextVar[bool] = ContextVar("committed_repository_config_only", default=False)


@contextmanager
def bind_config_git(executable: Path, *, committed_only: bool = False) -> Iterator[None]:
    token = _COMMAND.set(executable)
    policy = _COMMITTED_ONLY.set(committed_only)
    try:
        yield
    finally:
        _COMMITTED_ONLY.reset(policy)
        _COMMAND.reset(token)


def allows_working_tree_config() -> bool:
    return not _COMMITTED_ONLY.get()


def config_git(root: Path, env: dict[str, str]) -> str:
    selected = _COMMAND.get()
    if selected is None:
        return "git"
    if not selected.is_absolute() or selected.resolve().is_relative_to(root.resolve()):
        raise ValueError("Committed config Git executable cannot be in the source or anchor checkout")
    env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    return str(selected)
