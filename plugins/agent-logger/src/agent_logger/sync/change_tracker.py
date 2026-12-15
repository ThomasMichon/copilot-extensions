"""Durable local session-signature tracking for incremental sync.

Re-walking and re-diffing the entire session-state tree on every scheduled
push is expensive once the corpus grows large -- especially when the
transport crosses a slow filesystem bridge (e.g. WSL's DrvFS view of a
Windows path), where even a no-op rsync invocation that only *compares*
mtimes/sizes can take long enough to exceed the engine's own subprocess
timeout. This module keeps a small local SQLite record of each session's
last-synced content signature, computed from local, native file stats only
(never rsync, never the network), so a routine run can cheaply ask "what
actually changed since last time?" and hand the target only that narrow set
via ``Target.push(..., include_sessions=...)``.

This is a *local* optimization, never a second source of truth: the
destination is always authoritative. A periodic full reconciliation pass
(see :func:`ChangeTracker.should_full_sync`) and the explicit ``run --full``
escape hatch exist precisely so local drift (a corrupted/stale tracker db,
or a change this signature scheme itself can't see -- e.g. a session the
tracker never knew about) is never permanent. This is a stat-based
signature, the same bound every target's own transport already accepts
(rsync without ``--checksum``, this module's own size/mtime compare): a
file whose *content* changes while its size and mtime are both deliberately
restored to their prior values is invisible to this scheme and to the
underlying transport alike, full reconciliation included -- see the
``session-sync-setup`` skill's "Change tracking" section for the operator
workflow.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agent_logger.sync.detritus import (
    DetritusLimitExceeded,
    discover_session_tree_detritus,
)


def resolve_settings(raw: dict[str, Any]) -> dict[str, Any]:
    """Fill in defaults for a repo/machine-config ``sync.change_tracking`` block.

    On by default: a routine push only considers sessions whose local
    signature changed since the last sync. ``full_sync_interval_hours``
    periodically forces a full, segmented reconciliation (``<= 0`` disables
    the cadence; only ``run --full`` forces one after the first).
    ``batch_size`` bounds sessions per push call during a full pass so one
    rsync invocation can't exceed the engine's own subprocess timeout.
    ``db_path`` overrides the default ``<home>/sync-state.db`` (see
    :func:`resolve_db_path`).
    """
    return {
        "enabled": bool(raw.get("enabled", True)),
        "full_sync_interval_hours": float(raw.get("full_sync_interval_hours", 24)),
        "batch_size": int(raw.get("batch_size") or 100),
        "db_path": raw.get("db_path"),
    }

_SCHEMA = """
CREATE TABLE IF NOT EXISTS session_signatures (
    session_id TEXT PRIMARY KEY,
    signature TEXT NOT NULL,
    synced_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_LAST_FULL_SYNC_KEY = "last_full_sync_at"
_TRACKER_IDENTITY_KEY = "tracker_identity"
_INDEX_SIGNATURE_KEY = "index_signature"
#: Sentinel relpath for the provenance sidecar's own stat entry -- distinct
#: from any real in-tree relative path, so it can never collide.
_PROVENANCE_ENTRY = "\0provenance"
#: Global session-index files -- transferred alongside (not under)
#: session-state/ for an unfiltered push (see
#: ``agent_logger.sync.targets.base.SESSION_INDEX_NAMES``, duplicated here
#: as a narrow literal tuple to avoid importing the targets package from
#: this lower-level module).
_INDEX_NAMES = ("session-store.db", "session-store.db-wal", "session-store.db-shm")


def _compute_index_signature(source: Path) -> str:
    """Stat-only signature over the global session-index files, so an
    index-only change (no individual session touched) is still detected --
    per-session signatures alone would never see it."""
    hasher = hashlib.sha256()
    entries: list[tuple[str, int, int]] = []
    for name in _INDEX_NAMES:
        try:
            stat_result = (source / name).stat()
        except OSError:
            continue
        entries.append((name, stat_result.st_size, stat_result.st_mtime_ns))
    for name, size, mtime_ns in sorted(entries):
        hasher.update(f"{name}\0{size}\0{mtime_ns}\n".encode())
    return hasher.hexdigest()


def compute_signature(
    session_dir: Path,
    provenance_file: Path | None = None,
    excluded_roots: tuple[Path, ...] = (),
    member_filter: Callable[[str], bool] | None = None,
) -> str:
    """Cheap content signature: sha256 over every file's sorted (relpath,
    size, mtime_ns), plus *provenance_file*'s own stat when it exists.

    Stat-only -- never reads file content -- so this stays fast even over a
    slow filesystem bridge. Changes whenever a file is added, removed, or
    its size/mtime changes (covers appends, truncations, and touches).
    *provenance_file* covers the push contract's per-session
    ``provenance/<id>.json`` sidecar (transferred alongside
    ``session-state/<id>``, see :func:`~agent_logger.sync.targets.base.
    rsync_session_filters`): without it, updating only the sidecar would
    leave the signature unchanged and the update would never be detected.
    *excluded_roots* (session-relative paths as returned by
    :func:`~agent_logger.sync.detritus.discover_session_tree_detritus`, or
    absolute paths under *session_dir*) skips generated-artifact subtrees
    (node_modules, browser profiles, venvs...) the transport never sends --
    without this, churn inside an excluded subtree would mark the session
    "changed" and trigger a wasted push of content that gets filtered right
    back out, and walking deep detritus trees would waste I/O.
    *member_filter*, when given, keeps only the session-relative POSIX
    paths it accepts -- the same filter the target applies to what it
    publishes (``sync.session_files``), so a file that is never published
    never marks its session changed.
    """
    normalized_excluded: set[Path] = set()
    for root in excluded_roots:
        if root.is_absolute():
            try:
                normalized_excluded.add(root.relative_to(session_dir))
            except ValueError:
                continue
        else:
            normalized_excluded.add(root)

    hasher = hashlib.sha256()
    entries: list[tuple[str, int, int]] = []
    if Path(".") not in normalized_excluded:
        for dirpath, dirnames, filenames in os.walk(session_dir):
            current = Path(dirpath)
            rel_dir = current.relative_to(session_dir)
            if normalized_excluded:
                dirnames[:] = [
                    name
                    for name in dirnames
                    if (rel_dir / name) not in normalized_excluded
                ]
            for name in filenames:
                rel_path = rel_dir / name
                if normalized_excluded and rel_path in normalized_excluded:
                    continue
                path = current / name
                if not path.is_file():
                    continue
                rel = rel_path.as_posix()
                if member_filter is not None and not member_filter(rel):
                    continue
                try:
                    stat_result = path.stat()
                except OSError:
                    continue
                entries.append((rel, stat_result.st_size, stat_result.st_mtime_ns))
    if provenance_file is not None:
        try:
            stat_result = provenance_file.stat()
        except OSError:
            pass
        else:
            entries.append(
                (_PROVENANCE_ENTRY, stat_result.st_size, stat_result.st_mtime_ns)
            )
    for rel, size, mtime_ns in sorted(entries):
        hasher.update(f"{rel}\0{size}\0{mtime_ns}\n".encode())
    return hasher.hexdigest()


def chunked(items: Iterable[str], size: int) -> Iterator[list[str]]:
    """Split *items* into lists of at most *size* -- bounds one rsync call's
    directory-walk cost so a large corpus can't exceed the engine's own
    subprocess timeout (see :mod:`agent_logger.sync.engine`'s segmented
    full-sync path).
    """
    batch: list[str] = []
    for item in items:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


@contextmanager
def _connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        conn.executescript(_SCHEMA)
        yield conn
        conn.commit()
    finally:
        conn.close()


def resolve_db_path(db_path_setting: str | None, home: Path) -> Path:
    """Resolve a configured (or default) change-tracker db path.

    Shared by the engine (single-config runs) and tenancy (per-tenant db
    naming, same pattern as ``chronicle.db_path``) so both agree on the
    fallback without either owning the other's config resolution. A
    relative *db_path_setting* is anchored to *home*, never the process cwd
    -- a detached sync (see :mod:`agent_logger.sync.spawn`) runs from a
    throwaway staging directory it deletes on exit, so resolving against cwd
    there would silently lose the tracker db (and its full-sync marker)
    after every detached run, forcing an unnecessary full reconciliation
    each time.
    """
    if db_path_setting:
        path = Path(db_path_setting).expanduser()
        return path if path.is_absolute() else home / path
    return home / "sync-state.db"


class ChangeTracker:
    """Per-target durable record of each session's last-synced signature.

    *member_filter* and *include_provenance* narrow every signature to what
    the target actually publishes (see :func:`compute_signature`); the
    defaults consider every session file plus its provenance sidecar.
    """

    def __init__(
        self,
        db_path: Path,
        *,
        member_filter: Callable[[str], bool] | None = None,
        include_provenance: bool = True,
    ) -> None:
        self.db_path = db_path
        self.member_filter = member_filter
        self.include_provenance = include_provenance

    def _signature(self, session_dir: Path, provenance_dir: Path) -> str:
        return compute_signature(
            session_dir,
            provenance_dir / f"{session_dir.name}.json" if self.include_provenance else None,
            discover_session_tree_detritus(session_dir).roots,
            self.member_filter,
        )

    def _try_signature(
        self,
        session_dir: Path,
        provenance_dir: Path,
        skipped: dict[str, str] | None = None,
    ) -> str | None:
        try:
            return self._signature(session_dir, provenance_dir)
        except DetritusLimitExceeded as exc:
            if skipped is not None:
                skipped[session_dir.name] = str(exc)
            return None

    def changed_sessions(
        self,
        source: Path,
        session_ids: Iterable[str] | None = None,
        *,
        skipped: dict[str, str] | None = None,
    ) -> set[str]:
        """Session ids whose on-disk signature differs from (or has no)
        stored record.

        ``session_ids``, when given, scopes the scan to just those ids (e.g.
        a repo-allowlist's already-narrowed set) rather than every session
        under *source*. Sessions whose ``files/`` tree exceeds bounded detritus
        discovery limits are omitted (and recorded in *skipped* when given) so
        one oversized session cannot abort sync for every other session.
        """
        session_state = source / "session-state"
        if not session_state.is_dir():
            return set()
        provenance_dir = source / "provenance"
        candidates = (
            [session_state / sid for sid in session_ids]
            if session_ids is not None
            else list(session_state.iterdir())
        )
        changed: set[str] = set()
        with _connect(self.db_path) as conn:
            for candidate in candidates:
                if not candidate.is_dir():
                    continue
                signature = self._try_signature(candidate, provenance_dir, skipped)
                if signature is None:
                    continue
                row = conn.execute(
                    "SELECT signature FROM session_signatures WHERE session_id = ?",
                    (candidate.name,),
                ).fetchone()
                if row is None or row[0] != signature:
                    changed.add(candidate.name)
        return changed

    def record(self, source: Path, session_ids: Iterable[str]) -> None:
        """Persist the current signature for each of *session_ids* as synced.

        Recomputes each signature *now* -- fine for direct/manual use, but a
        push caller should prefer :meth:`snapshot` (before the transfer) +
        :meth:`record_signatures` (after it succeeds) so a signature recorded
        as synced can never reflect content that only arrived during/after
        the transfer (see :meth:`record_signatures`).
        """
        self.record_signatures(self.snapshot(source, session_ids))

    def snapshot(
        self,
        source: Path,
        session_ids: Iterable[str],
        *,
        skipped: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Capture each of *session_ids*'s current signature.

        Call this **before** invoking the target's transport, then persist
        the result via :meth:`record_signatures` only after the push
        succeeds. Recomputing the signature *after* the transfer instead
        (as a naive ``record()`` would) can capture a live session's append
        that happened during the push but was never actually transferred --
        permanently marking it "synced" until some other change or a full
        reconciliation happens to catch it. Sessions exceeding detritus
        discovery bounds are omitted and recorded in *skipped* when provided.
        """
        session_state = source / "session-state"
        provenance_dir = source / "provenance"
        signatures: dict[str, str] = {}
        for session_id in session_ids:
            session_dir = session_state / session_id
            if not session_dir.is_dir():
                continue
            signature = self._try_signature(session_dir, provenance_dir, skipped)
            if signature is None:
                continue
            signatures[session_id] = signature
        return signatures

    def record_signatures(self, signatures: dict[str, str]) -> None:
        """Persist pre-captured signatures (see :meth:`snapshot`) as synced."""
        if not signatures:
            return
        now = time.time()
        with _connect(self.db_path) as conn:
            for session_id, signature in signatures.items():
                conn.execute(
                    "INSERT INTO session_signatures (session_id, signature, synced_at) "
                    "VALUES (?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET "
                    "signature=excluded.signature, synced_at=excluded.synced_at",
                    (session_id, signature, now),
                )

    def known_session_ids(self) -> set[str]:
        """Every session id this tracker currently holds a signature for."""
        with _connect(self.db_path) as conn:
            rows = conn.execute("SELECT session_id FROM session_signatures").fetchall()
        return {row[0] for row in rows}

    def vanished_sessions(self, source: Path) -> set[str]:
        """Known session ids with no corresponding directory under *source*
        anymore -- e.g. locally compacted/pruned since the last sync. The
        destination copy is reclaimed by the existing age-based
        :meth:`~agent_logger.sync.targets.base.Target.prune`, not by this
        tracker; this is only for keeping the local db from accumulating
        stale rows forever.
        """
        known = self.known_session_ids()
        if not known:
            return set()
        session_state = source / "session-state"
        present = (
            {d.name for d in session_state.iterdir() if d.is_dir()}
            if session_state.is_dir()
            else set()
        )
        return known - present

    def forget(self, session_ids: Iterable[str]) -> None:
        """Drop stored signatures for sessions that no longer exist locally."""
        with _connect(self.db_path) as conn:
            conn.executemany(
                "DELETE FROM session_signatures WHERE session_id = ?",
                [(session_id,) for session_id in session_ids],
            )

    def should_full_sync(self, interval_hours: float) -> bool:
        """Whether a periodic full reconciliation pass is due.

        Always ``True`` for a from-scratch db (no full sync ever recorded).
        ``interval_hours <= 0`` disables the periodic cadence thereafter --
        every later run stays incremental until an explicit ``run --full``.
        """
        with _connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT value FROM sync_meta WHERE key = ?", (_LAST_FULL_SYNC_KEY,)
            ).fetchone()
        if row is None:
            return True
        if interval_hours <= 0:
            return False
        return (time.time() - float(row[0])) >= interval_hours * 3600

    def mark_full_sync(self) -> None:
        """Record that a full reconciliation pass just completed."""
        with _connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO sync_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_LAST_FULL_SYNC_KEY, str(time.time())),
            )

    def identity_changed(self, identity: str) -> bool:
        """Whether *identity* (the effective source/destination/machine this
        tracker's signatures were last recorded against) differs from what
        was last recorded here.

        A db keyed only by its own filename (e.g. a reused ``db_path``, or a
        config's ``sync.target``/path changed in place) can otherwise reuse
        stale signatures and a stale full-sync timestamp for a *different*
        destination than the one they actually describe, silently skipping
        sessions at the new destination that were never really synced there.
        A from-scratch db (no identity ever recorded) reports no change --
        the caller is expected to still record the identity once this pass
        completes.
        """
        with _connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT value FROM sync_meta WHERE key = ?", (_TRACKER_IDENTITY_KEY,)
            ).fetchone()
        return row is not None and row[0] != identity

    def record_identity(self, identity: str) -> None:
        """Record the source/destination/machine identity this tracker's
        signatures currently describe."""
        with _connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO sync_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_TRACKER_IDENTITY_KEY, identity),
            )

    def index_changed(self, source: Path) -> bool:
        """Whether the global session-index files' own stat signature
        differs from what was last recorded.

        An index-only change (every individual session's own signature
        unchanged) would otherwise never be detected by per-session change
        tracking alone, leaving an unfiltered destination's index stale.
        """
        signature = _compute_index_signature(source)
        with _connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT value FROM sync_meta WHERE key = ?", (_INDEX_SIGNATURE_KEY,)
            ).fetchone()
        return row is None or row[0] != signature

    def record_index(self, source: Path) -> None:
        """Persist the global session-index files' current stat signature
        as synced (see :meth:`index_changed`).

        Recomputes *now* -- a push caller should prefer :meth:`snapshot_index`
        (before the transfer) + :meth:`record_index_signature` (after it
        succeeds), for the same before/after-the-transfer reason as
        :meth:`snapshot`/:meth:`record_signatures`.
        """
        self.record_index_signature(_compute_index_signature(source))

    def snapshot_index(self, source: Path) -> str:
        """Capture the index files' current signature -- call before the
        transfer, then persist via :meth:`record_index_signature` only
        after it succeeds."""
        return _compute_index_signature(source)

    def record_index_signature(self, signature: str) -> None:
        """Persist a pre-captured index signature (see :meth:`snapshot_index`)."""
        with _connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO sync_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_INDEX_SIGNATURE_KEY, signature),
            )

    def invalidate_index(self) -> None:
        """Discard any stored index signature -- used when the index itself
        had a deferred (locked) file during a push, so a stale recorded
        signature never masks the fact the index was NOT actually
        transferred this pass; the next run re-detects it as changed."""
        with _connect(self.db_path) as conn:
            conn.execute(
                "DELETE FROM sync_meta WHERE key = ?", (_INDEX_SIGNATURE_KEY,)
            )

    def reset(self) -> None:
        """Discard every stored signature and full-sync marker.

        The operator-invoked "doctor" escape hatch for local/upstream drift:
        pairing this with ``run --full`` forces a complete, from-scratch
        reconciliation against the real destination (always authoritative)
        and rebuilds every signature from what that reconciliation actually
        pushed, rather than trusting a potentially stale local db.
        """
        with _connect(self.db_path) as conn:
            conn.execute("DELETE FROM session_signatures")
            conn.execute("DELETE FROM sync_meta")
