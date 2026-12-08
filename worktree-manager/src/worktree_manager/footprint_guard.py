"""Refuse a Manager whose environment pins the footprint a migration moved away from.

A session launched before ``footprint migrate`` keeps the roots it was started
with (``WORKTREE_MANAGER_ROOT``, or the slot its interpreter runs from). After
the migration switches the profile's selector, that session would keep writing
state the selected footprint no longer reads. The migration records which
footprint it left selected in ``footprint-migration/selected.json``; a Manager
running from the other footprint then refuses, asking for a restart.

The check is one selector read and one small JSON read, stdlib only. It never
refuses while a maintenance record is held (the migration itself runs then),
for ``footprint`` and ``doctor``, for a source run that pins no root, or when
``COPILOT_EXTENSIONS_ALLOW_STALE_FOOTPRINT=1`` overrides it.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

SELECTED_FILE = "selected.json"
OVERRIDE = "COPILOT_EXTENSIONS_ALLOW_STALE_FOOTPRINT"
EXIT_STALE = 75
_EXEMPT = frozenset({"footprint", "doctor"})
# The footprint each migration direction moves state to.
_TARGET = {"legacy-to-new": "new", "new-to-legacy": "legacy"}
_FOOTPRINT_NAMES = {"new": "the new footprint", "legacy": "the legacy footprint"}


def _home(environ: Mapping[str, str]) -> Path:
    # Path.home()'s source per platform, read from ``environ`` rather than the process.
    value = environ.get("USERPROFILE" if os.name == "nt" else "HOME")
    return Path(value) if value else Path.home()


def _same(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def _running_root(environ: Mapping[str, str]) -> Path | None:
    """The Manager root this process reads and writes; ``None`` for a bare source run."""
    pinned = environ.get("WORKTREE_MANAGER_ROOT")
    if pinned:
        return Path(pinned).expanduser()
    prefix = Path(sys.prefix)
    if prefix.name == ".venv":
        prefix = prefix.parent
    return prefix.parent.parent if prefix.parent.name == "versions" else None


def _side(root: Path, home: Path) -> str | None:
    if _same(root, home / ".worktree-manager"):
        return "legacy"
    if _same(root, home / ".copilot-extensions" / "apps" / "worktree-manager"):
        return "new"
    return None


def _selector(home: Path) -> str | None:
    """The profile's selector; ``None`` when it cannot be read (never guess)."""
    try:
        value = (home / ".copilot-extensions" / "install-footprint").read_text(encoding="utf-8")
    except FileNotFoundError:
        return "legacy"
    except (OSError, ValueError):
        return None
    value = value.strip()
    return value if value in _TARGET.values() else None


def _selected(home: Path) -> Mapping[str, object] | None:
    path = home / ".copilot-extensions" / "footprint-migration" / SELECTED_FILE
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def stale(running: str, home: Path, environ: Mapping[str, str]) -> str | None:
    """Why a writer of footprint ``running`` must restart, or ``None``.

    Only a completed switch away from ``running`` refuses: the selector names the
    other footprint and the last migration moved state there.
    """
    if environ.get(OVERRIDE) == "1":
        return None
    if os.path.lexists(home / ".copilot-extensions" / "maintenance"):
        return None
    selector = _selector(home)
    if selector is None or selector == running:
        return None
    marker = _selected(home)
    if marker is None or marker.get("selector") != selector:
        return None
    if _TARGET.get(str(marker.get("direction"))) != selector:
        return None
    return (
        f"restart this session; state moved to {_FOOTPRINT_NAMES[selector]}: "
        f"install-footprint={selector}, migration {marker.get('migrationId')}. "
        f"This process still runs from {_FOOTPRINT_NAMES[running]}"
    )


def refusal(args: Sequence[str], environ: Mapping[str, str] | None = None) -> str | None:
    """The message a Manager invoked with ``args`` refuses with, or ``None``."""
    if args and args[0] in _EXEMPT:
        return None
    env = os.environ if environ is None else environ
    root = _running_root(env)
    if root is None:
        return None
    home = _home(env)
    running = _side(root, home)
    if running is None:
        return None
    reason = stale(running, home, env)
    if reason is None:
        return None
    return f"{reason} ({root}). Set {OVERRIDE}=1 to override."
