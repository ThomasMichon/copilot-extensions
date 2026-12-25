"""Read-only path arithmetic for the standalone application footprint.

An application slot runs at ``<suite>/apps/<application>/versions/<v>/.venv``.
Its Worktrees configuration owner is the sibling application root and its
registry is ``<suite>/registry``. Detection follows the running interpreter,
never inherited root variables, so an invocation stays on its own footprint.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SUITE_DIRECTORY = ".copilot-extensions"
LEGACY_REGISTRY_DIRECTORY = ".agent-worktrees"  # marketplace-isolation: allow registry


def application_root(
    application: str, *, prefix: str | os.PathLike[str] | None = None,
    origin: str | os.PathLike[str] | None = None,
) -> Path | None:
    """The running application-footprint root, or None for any other layout.

    ``origin`` (normally the caller's ``__file__``) must be installed in the
    running environment, so a source checkout never borrows a slot's identity.
    """
    environment = Path(sys.prefix if prefix is None else prefix)
    slot = environment.parent
    root = slot.parent.parent
    if (
        environment.name != ".venv" or slot.parent.name != "versions"
        or root.name != application or root.parent.name != "apps"
    ):
        return None
    if origin is not None and not Path(origin).resolve().is_relative_to(environment.resolve()):
        return None
    return root


def worktrees_runtime_root(application: Path) -> Path:
    """The sibling Worktrees application root that owns configuration reads."""
    return application.parent / "agent-worktrees"


def registry_root(application: Path) -> Path:
    """The suite registry that replaces the legacy ``~/.agent-worktrees`` registry."""
    return application.parent.parent / "registry"


def retained_runtime_sdk(prefix: str | os.PathLike[str] | None = None) -> Path | None:
    """The executing slot's retained runtime resolver, never a borrowed copy."""
    environment = Path(sys.prefix if prefix is None else prefix)
    # Only a nested version-slot ``.venv`` keeps the SDK beside it; a legacy
    # POSIX ``<root>/.venv -> versions/<v>`` link keeps it inside the target.
    nested = environment.name == ".venv" and environment.parent.parent.name == "versions"
    slot = environment.parent if nested else environment
    path = slot / ".runtime-bootstrap" / "versioned_runtime.py"
    return path if path.is_file() and not path.is_symlink() else None


def _cell_key(cell: object) -> str:
    path = Path(os.path.abspath(str(cell)))
    # The footprint migration relocates <profile>/.agent-worktrees to
    # <profile>/.copilot-extensions/registry; both name the same native cell.
    if path.name == "registry" and path.parent.name == SUITE_DIRECTORY:
        path = path.parent.parent / LEGACY_REGISTRY_DIRECTORY
    return os.path.normcase(str(path))


def same_installation_cell(first: object, second: object) -> bool:
    """Whether two native registry cells are the same cell on either footprint."""
    return _cell_key(first) == _cell_key(second)


def same_owner(fresh: Mapping[str, Any], delivered: Mapping[str, Any]) -> bool:
    """Whether a delivered context names the same repository and native cell."""
    return fresh["repository_id"] == delivered["repository_id"] and same_installation_cell(
        fresh["installation_cell"], delivered["installation_cell"],
    )
