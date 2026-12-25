"""Optional command binding for checkout-sensitive committed configuration reads."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_COMMAND: ContextVar[Path | None] = ContextVar("committed_config_git", default=None)


@contextmanager
def bind_config_git(executable: Path) -> Iterator[None]:
    token = _COMMAND.set(executable)
    try:
        yield
    finally:
        _COMMAND.reset(token)


def config_git(root: Path, env: dict[str, str]) -> str:
    selected = _COMMAND.get()
    if selected is None:
        return "git"
    if not selected.is_absolute() or selected.resolve().is_relative_to(root.resolve()):
        raise ValueError("Committed config Git executable cannot be in the source or anchor checkout")
    env.update(GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    return str(selected)
