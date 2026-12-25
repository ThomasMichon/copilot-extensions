"""Lightweight canonical installation-root resolution shared by config and early CLI entries."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from . import registry_paths


def home_dir() -> Path:
    """Cross-platform home directory, honoring ``AGENT_HOME`` sandbox overrides."""
    override = os.environ.get("AGENT_HOME", "").strip()
    if override:
        return Path(os.path.abspath(override))
    if sys.platform == "win32":
        return Path(os.environ.get("USERPROFILE", str(Path.home())))
    return Path.home()


def legacy_install_dir() -> Path:
    """Legacy shared runtime root (``~/.agent-worktrees/``)."""
    return home_dir() / ".agent-worktrees"  # marketplace-isolation: allow legacy compatibility root


def install_dir() -> Path:
    """Control/monitor namespace; honors standalone app footprints and cell registries."""
    from .app_footprint import current

    if (app := current()) is not None:
        return app.root
    return Path(os.path.abspath(registry_paths.registry_root(legacy_install_dir())))
