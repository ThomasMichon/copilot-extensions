"""Distinguish repository targets from the canonical non-repository user source."""

from __future__ import annotations

from pathlib import Path

from .discover import USER_SCOPE_NAME, user_package_root


def is_user_source(name: object, path: object, home: Path | None = None) -> bool:
    """Recognize source identity, without excluding a real same-named repository."""
    return (
        name == USER_SCOPE_NAME and isinstance(path, Path)
        and path.resolve() == user_package_root(home).resolve()
    )
