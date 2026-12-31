"""Creation and admission of the Codespaces runtime state directory."""

from __future__ import annotations

import os
from pathlib import Path


def checked_runtime_dir(root: Path, *, create: bool = False) -> Path:
    """Require an owned, direct runtime directory; create missing state privately."""
    from agent_procutil._daemon_instance_store import _root

    root = _root(root, create=create)
    if os.name != "nt" and root.lstat().st_mode & 0o022:
        raise OSError(f"Legacy exclusion root permits untrusted writes: {root}")
    return root


def ensure_runtime_directory(root: Path) -> None:
    """Report admission failures through the normal CLI error path."""
    try:
        checked_runtime_dir(root, create=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RuntimeError(
            f"Cannot use Codespaces runtime directory {root} ({exc}); "
            "verify that it is an ordinary directory owned by the current user "
            "and review previously writable state before removing group/other write permissions"
        ) from exc
