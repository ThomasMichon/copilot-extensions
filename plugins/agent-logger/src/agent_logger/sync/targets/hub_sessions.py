"""Inspection and compaction of sessions already published to a hub destination.

Hub compaction judges each published session by its ``workspace.yaml``
timestamps and working directory, never by filesystem mtimes, which are
unreliable on OneDrive online-only placeholders.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from agent_logger import sessions
from agent_logger.sync.worktree_state_preservation import require_disposable_tree

if TYPE_CHECKING:
    from agent_logger.sync.protection import ProtectionSettings


def _parse_iso(ts: str) -> datetime | None:
    """Parse an ISO-8601 timestamp (tolerating a trailing ``Z``)."""
    raw = (ts or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _hub_session_age_days(session_dir: Path, now: datetime) -> float | None:
    """Age in days from a hub session's ``workspace.yaml`` timestamps.

    Uses ``updated_at`` then ``created_at`` -- never filesystem mtime, which is
    unreliable on OneDrive online-only placeholders. ``None`` if no timestamp.
    """
    ws_file = session_dir / "workspace.yaml"
    if not ws_file.is_file():
        return None
    try:
        ws = sessions.parse_workspace_text(
            ws_file.read_text(encoding="utf-8", errors="replace")
        )
    except OSError:
        return None
    for key in ("updated_at", "created_at"):
        dt = _parse_iso(ws.get(key, ""))
        if dt is not None:
            return (now - dt).total_seconds() / 86400.0
    return None


def _hub_session_cwd(session_dir: Path) -> str:
    """Normalized cwd/git_root from a hub session's ``workspace.yaml`` ("" if none)."""
    ws_file = session_dir / "workspace.yaml"
    if not ws_file.is_file():
        return ""
    try:
        ws = sessions.parse_workspace_text(
            ws_file.read_text(encoding="utf-8", errors="replace")
        )
    except OSError:
        return ""
    raw = (ws.get("cwd") or ws.get("git_root") or "").strip()
    return os.path.normcase(os.path.normpath(raw)) if raw else ""


def compact_hub_sessions(
    state: Path,
    archived: Path,
    min_age_days: int,
    codec: str,
    *,
    tracked_paths: set[str] | None,
    dry_run: bool,
    protection: ProtectionSettings | None = None,
) -> int:
    now = datetime.now(timezone.utc)
    compacted = 0
    protected = protection is not None and protection.enabled
    for directory in state.iterdir():
        if not directory.is_dir() or not (directory / sessions.EVENTS_MEMBER).exists():
            continue
        if sessions.is_archived(directory.name, archived, codec):
            continue
        if tracked_paths is not None:
            cwd = _hub_session_cwd(directory)
            if cwd and cwd in tracked_paths:
                continue
        age = _hub_session_age_days(directory, now)
        if age is None or age < min_age_days:
            continue
        if protected and protection is not None:
            from agent_logger.sync.protected_archive import (
                ProtectedArchiveError,
                archive_protected_session,
                has_unresolved_live_projection,
            )

            if has_unresolved_live_projection(state.parent, directory.name, protection):
                continue
            if dry_run:
                require_disposable_tree(directory)
                compacted += 1
                continue
            try:
                archive_protected_session(
                    directory, archived, codec=codec, protection=protection,
                )
            except (ProtectedArchiveError, OSError, ValueError):
                continue
            compacted += 1
            continue
        if dry_run:
            require_disposable_tree(directory)
            compacted += 1
            continue
        ref = sessions.archive_session(directory, archived, codec=codec)
        if sessions.verify_archive(ref):
            compacted += 1
        else:
            sessions.remove_archive(ref)
    return compacted


def reconcile_hub_sessions(
    base: Path,
    archived: Path,
    state: Path,
    *,
    dry_run: bool,
    protection: ProtectionSettings | None = None,
) -> int:
    """Remove uncompressed hub sessions once a verified archive covers them."""
    if protection is not None and protection.enabled:
        from agent_logger.sync.protected_archive import reconcile_protected_hub

        return reconcile_protected_hub(base, archived, state, protection, dry_run=dry_run)
    removed_ids: set[str] = set()
    for arc in archived.iterdir():
        if not arc.is_file() or not any(
            arc.name.endswith(s) for s in sessions._ARCHIVE_SUFFIXES
        ):
            continue
        sid = sessions._archive_stem(arc)
        live = state / sid
        if sid in removed_ids or not live.is_dir():
            continue
        ref = sessions.SessionRef(id=sid, kind="archive", path=arc, store=archived)
        if not sessions.verify_archive(ref):
            continue
        if dry_run:
            require_disposable_tree(live)
        if dry_run or sessions.force_rmtree(live):
            # Count successful removes only; OneDrive placeholders can defeat rmtree.
            removed_ids.add(sid)
    return len(removed_ids)
