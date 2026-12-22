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
            if record.driven_by != driver:
                record.driven_by = driver
                record.driven_by_revision += 1
                tracking._save_record_unlocked(record, path)
        return True
    except Exception:
        return False


def apply_for_embody(
    env: dict[str, str], raw_driver: str | None, record: WorktreeRecord, path: Path,
) -> str | None:
    driver: str | None
    if raw_driver is None:
        driver = getattr(record, "driven_by", None)
    else:
        driver = raw_driver.strip() or None
        if stamp_driven_by(path.stem, driver, path=path):
            record.driven_by = driver
        if driver is None:
            env.pop(ENV_VAR, None)
    if driver:
        env[ENV_VAR] = driver
    return driver
