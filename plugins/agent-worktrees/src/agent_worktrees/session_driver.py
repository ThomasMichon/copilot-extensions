"""Persist the Bridge driver label for the next worktree embodiment."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from .tracking import WorktreeRecord


ENV_VAR = "AGENT_BRIDGE_DRIVEN_BY"


class DriverPersistenceError(RuntimeError):
    """Raised when a worktree's saved driver label cannot be persisted."""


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
    worktree_id: str,
    driver: str | None,
    *,
    path: Path | None = None,
    require_record: bool = False,
) -> bool:
    """Save an explicit set or clear under the record lock; never create a record."""
    from . import tracking

    try:
        if path is None:
            path = tracking._owning_tracking_dir(worktree_id) / f"{worktree_id}.yaml"
        if not path.is_file():
            if require_record:
                raise DriverPersistenceError(
                    f"Could not save driver label for {worktree_id}: worktree record not found"
                )
            return False
        with tracking._RecordLock(path, require_sidecar=True):
            record = tracking.load_record(path)
            if record.driven_by != driver or (driver is None and record.driven_by_revision == 0):
                record.driven_by = driver
                record.driven_by_revision += 1
                tracking._save_record_unlocked(record, path)
        return True
    except DriverPersistenceError:
        raise
    except Exception as exc:
        raise DriverPersistenceError(
            f"Could not save driver label for {worktree_id}: {exc}"
        ) from exc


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
    stamp_driven_by(path.stem, driver, path=path, require_record=True)
    record.driven_by = driver
    if record.driven_by_revision == 0 or driver is None:
        record.driven_by_revision = max(record.driven_by_revision, 1)
    env[ENV_VAR] = driver or ""
    return driver


def apply_for_anchor(env: dict[str, str], raw_driver: str | None) -> str | None:
    if raw_driver is None:
        return (env.get(ENV_VAR) or "").strip() or None
    driver = raw_driver.strip() or None
    env[ENV_VAR] = driver or ""
    return driver


def read_mux_session_env(mux_bin: str, target: str, name: str, *, timeout: float = 2.0) -> str | None:
    from agent_procutil import no_window_kwargs

    try:
        result = subprocess.run(
            [mux_bin, "show-environment", "-t", target, name],
            capture_output=True, text=True, timeout=timeout, **no_window_kwargs(),
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line == f"-{name}":
            return None
        key, sep, value = line.partition("=")
        if sep and key == name:
            return value.strip() or None
    return None


def prepare_restart_driver(
    worktree_id: str,
    *,
    had_session: bool,
    driver: str | None,
    captured: str | None,
) -> tuple[dict[str, str | None], dict[str, Any] | None]:
    if driver is None and not captured:
        return {}, None
    persisted = (driver.strip() or None) if driver is not None else captured
    try:
        saved = stamp_driven_by(worktree_id, persisted, require_record=driver is not None)
    except DriverPersistenceError as exc:
        return {}, {
            "worktree_id": worktree_id, "had_session": had_session,
            "method": "failed", "ok": False, "error": str(exc),
        }
    return ({"driven_by": persisted} if saved else {}), None
