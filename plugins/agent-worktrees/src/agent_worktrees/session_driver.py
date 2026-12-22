"""Persist the Bridge driver label for the next worktree embodiment."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import yaml

if TYPE_CHECKING:
    from .tracking import WorktreeRecord


ENV_VAR = "AGENT_BRIDGE_DRIVEN_BY"


def preserve(record: WorktreeRecord, current: WorktreeRecord | None) -> None:
    if current is not None and current.driven_by_revision > record.driven_by_revision:
        record.driven_by = current.driven_by
        record.driven_by_revision = current.driven_by_revision


def serialized_fields(record: WorktreeRecord) -> str:
    fields: dict[str, str | int] = {}
    if record.driven_by:
        fields["driven_by"] = record.driven_by
    if record.driven_by_revision:
        # Keep the revision even after a clear so stale saves cannot restore a label.
        fields["driven_by_revision"] = record.driven_by_revision
    return yaml.safe_dump(fields, sort_keys=False) if fields else ""


def stamp_driven_by(
    worktree_id: str, driver: str | None, *, path: Path | None = None,
) -> bool:
    """Save an explicit set or clear under the record lock; never create a record."""
    from . import tracking

    try:
        if path is None:
            path = tracking._owning_tracking_dir(worktree_id) / f"{worktree_id}.yaml"
        if not path.is_file():
            return False
        with tracking._RecordLock(path, require_sidecar=True):
            record = tracking.load_record(path)
            if record.driven_by != driver or (driver is None and record.driven_by_revision == 0):
                record.driven_by = driver
                record.driven_by_revision += 1
                tracking._save_record_unlocked(record, path)
        return True
    except Exception:
        return False


def apply_saved(env: dict[str, str], record: WorktreeRecord | None) -> str | None:
    """Apply a saved driver selection or explicit clear to *env* without clobbering unset legacy records."""
    saved = record.driven_by if record is not None else None
    revision = record.driven_by_revision if record is not None else 0
    if saved:
        env[ENV_VAR] = saved
        return saved
    if revision > 0:
        env[ENV_VAR] = ""
        return None
    return (env.get(ENV_VAR) or "").strip() or None


def apply_for_embody(
    env: dict[str, str], raw_driver: str | None, record: WorktreeRecord, path: Path,
) -> str | None:
    if raw_driver is None:
        return apply_saved(env, record)
    driver = raw_driver.strip() or None
    if stamp_driven_by(path.stem, driver, path=path):
        record.driven_by = driver
        if record.driven_by_revision == 0 or driver is None:
            record.driven_by_revision = max(record.driven_by_revision, 1)
    env[ENV_VAR] = driver or ""
    return driver
