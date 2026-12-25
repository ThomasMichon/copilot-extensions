"""Typed access to the retained Manager runtime constructor fixture."""

from __future__ import annotations

from collections.abc import Callable
from types import ModuleType
from typing import cast

from worktree_manager import self_install


def runtime_installer() -> ModuleType:
    return cast(Callable[[], ModuleType], self_install._runtime_installer)()
