"""Refuse a legacy Worktrees run after a footprint migration moved its state.

A session launched before ``worktree-manager footprint migrate`` keeps the
legacy interpreter it was started with (for example through
``WORKTREE_MANAGER_ENGINE_ARGV``). Once the profile selects the new footprint
and the migration recorded that switch in ``footprint-migration/selected.json``,
such a run would keep writing legacy state nothing reads any more, so it
refuses and asks for a restart. A new-slot run after a rollback already refuses
through the selector opt-in check.

One selector read and one small JSON read, cached per process. Never refuses
while a maintenance record is held (the migration itself runs then), for a
source run, or when ``COPILOT_EXTENSIONS_ALLOW_STALE_FOOTPRINT=1`` overrides it.
The CLI checks it up front (``exit_if_stale``); ``app_footprint.current`` checks
it again for every other entry point.
"""
from __future__ import annotations

from functools import lru_cache
import json
import os
from pathlib import Path
import sys

OVERRIDE = "COPILOT_EXTENSIONS_ALLOW_STALE_FOOTPRINT"
EXIT_STALE = 75


def _same(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def _legacy_slot(prefix: Path, profile: Path) -> bool:
    slot = prefix.parent if prefix.name == ".venv" else prefix
    return _same(slot.parent, profile / ".agent-worktrees" / "versions")


@lru_cache(maxsize=4)
def stale_legacy(prefix: str, profile: str, override: str) -> str | None:
    """Why this legacy-slot run must restart, or ``None``."""
    if override == "1" or not profile or not _legacy_slot(Path(prefix), Path(profile)):
        return None
    suite = Path(profile) / ".copilot-extensions"
    if os.path.lexists(suite / "maintenance"):
        return None
    try:
        selector = (suite / "install-footprint").read_text(encoding="utf-8").strip()
        marker = json.loads((suite / "footprint-migration" / "selected.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (selector != "new" or not isinstance(marker, dict) or marker.get("selector") != "new"
            or marker.get("direction") != "legacy-to-new"):
        return None
    return (
        "restart this session; state moved to the new footprint: install-footprint=new, "
        f"migration {marker.get('migrationId')}. This process still runs the legacy "
        f"Worktrees installation ({prefix}). Set {OVERRIDE}=1 to override."
    )


def profile() -> str:
    return os.environ.get("USERPROFILE" if os.name == "nt" else "HOME", "")


def exit_if_stale() -> None:
    """Exit with ``EXIT_STALE`` and the reason when this run must restart."""
    reason = stale_legacy(sys.prefix, profile(), os.environ.get(OVERRIDE, ""))
    if reason:
        print(f"agent-worktrees: {reason}", file=sys.stderr)
        raise SystemExit(EXIT_STALE)
