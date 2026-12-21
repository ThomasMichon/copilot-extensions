"""Opt-in settled-source corpus layout normalization and append-only audit journal.

:func:`normalize_corpus` defaults to ``apply=False`` (dry-run). When
``apply=True``, every destructive or in-place mutation enforces:

- Pre-opened, validated, durably flushed append-only JSONL journal recording
  intent BEFORE each mutation and outcome afterward.
- Per-source publisher lock coordination (``.session-sync-rescue.lock``) and
  explicit ``writers_quiesced=True`` opt-in before deleting any live overlap.
- Settled-source age verification (``min_settle_hours``) on live overlaps,
  wrapped archives, and orphan selector sidecars.
- All-representation archive agreement before shared sidecar publication or
  live-overlap retirement.
- Exclusive, non-overwriting atomic sidecar publication (never overwriting a
  concurrently synced sidecar).
- Pre/post snapshot race guards aborting retirement on any observed change.
- Typed ``worktree-state`` preservation via :func:`require_disposable_tree`.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import tarfile
import tempfile
import time
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import suppress
from pathlib import Path
from typing import Any, TextIO

from agent_logger import sessions
from agent_logger.analytics_pricing import detect_archive_wrapper_prefix
from agent_logger.corpus_audit import (
    _MAX_SIDECAR_BYTES,
    _archive_set_for_id,
    _file_stamp,
    _hash_live_tree,
    _is_inuse_lock,
    _parse_sidecar_filename,
    _snapshot_tree,
    _tree_is_settled,
    _utcnow_iso,
    _verify_all_archives_agree,
    validate_min_settle_hours,
)
from agent_logger.corpus_audit import CORPUS_AUDIT_SCHEMA as CORPUS_AUDIT_SCHEMA
from agent_logger.corpus_audit import CORPUS_NORMALIZE_SCHEMA as CORPUS_NORMALIZE_SCHEMA
from agent_logger.corpus_audit import CORPUS_SCHEMA_VERSION as CORPUS_SCHEMA_VERSION
from agent_logger.corpus_audit import DEFAULT_JOURNAL_FILENAME as DEFAULT_JOURNAL_FILENAME
from agent_logger.corpus_audit import DEFAULT_MIN_SETTLE_HOURS as DEFAULT_MIN_SETTLE_HOURS
from agent_logger.corpus_audit import EXTRACTABLE_SIDECARS as EXTRACTABLE_SIDECARS
from agent_logger.corpus_audit import KNOWN_HOUSEKEEPING_DIRS as KNOWN_HOUSEKEEPING_DIRS
from agent_logger.corpus_audit import NORMALIZE_ACTIONS as NORMALIZE_ACTIONS
from agent_logger.corpus_audit import PRUNABLE_ORPHAN_SIDECARS as PRUNABLE_ORPHAN_SIDECARS
from agent_logger.corpus_audit import audit_corpus as audit_corpus
from agent_logger.sync.lock import sync_lock
from agent_logger.sync.provenance import existing_real_directory, is_link_or_reparse
from agent_logger.sync.publication_directory import publication_directory
from agent_logger.sync.worktree_state_preservation import (
    WorktreeStatePreservationError,
    require_disposable_tree,
)

BeforeRetireHook = Callable[[str, Path], None]
_SOURCE_RESCUE_LOCK = ".session-sync-rescue.lock"


class _DurableJournal:
    """Pre-opened, no-follow, fsync-per-record JSONL normalization journal."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: TextIO | None = None

    def open(self) -> None:
        parent = existing_real_directory(self.path.parent)
        if parent is None:
            raise OSError(f"journal parent is not a real directory: {self.path.parent}")
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            pass
        else:
            if is_link_or_reparse(self.path, info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise OSError(f"journal path is not a regular file: {self.path}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise OSError(f"journal path is not a regular file: {self.path}")
            self._fh = os.fdopen(fd, "a", encoding="utf-8", newline="\n")
        except BaseException:
            os.close(fd)
            raise

    def write(self, entry: dict[str, Any]) -> None:
        if self._fh is None:
            raise RuntimeError("normalization journal is not open")
        self._fh.write(json.dumps(entry, sort_keys=True, ensure_ascii=True) + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def close(self) -> None:
        if self._fh is not None:
            with suppress(OSError):
                self._fh.close()
            self._fh = None


def _publish_bytes_exclusive(store: Path, filename: str, data: bytes) -> bool:
    """Atomically publish *filename* inside *store* only if absent (never overwrite).

    Returns ``True`` if created, ``False`` if *filename* already existed.
    """
    with publication_directory(store, create=False) as pub:
        fd, tmp_name = tempfile.mkstemp(
            dir=str(store), prefix=f".{filename}.", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.link(tmp_path, store / filename)
            except FileExistsError:
                return False
            pub.sync()
            return True
        finally:
            with suppress(OSError):
                tmp_path.unlink()


def _source_root_for_target(corpus_root: Path, source_key: str) -> Path:
    parts = source_key.split("/")
    candidate = corpus_root.joinpath(*parts)
    real = existing_real_directory(candidate)
    if real is None:
        raise OSError(f"source root is missing or unsafe: {candidate}")
    return real


def _extract_missing_sidecars_apply(
    archive_path: Path, session_id: str
) -> tuple[str, dict[str, Any]]:
    store = existing_real_directory(archive_path.parent)
    if store is None:
        return "skipped_unsafe", {}

    agree, arc_paths, _ = _verify_all_archives_agree(store, session_id)
    if not agree or archive_path not in arc_paths:
        return "skipped_conflict", {"reason": "archive_set_disagrees_or_unreadable"}

    before_stamps = {p: _file_stamp(p) for p in arc_paths}
    if any(st is None for st in before_stamps.values()):
        return "skipped_missing_or_unsafe", {}

    codec = sessions.codec_for_archive(archive_path)
    wanted = {m for m in EXTRACTABLE_SIDECARS if _file_stamp(store / f"{session_id}.{m}") is None}
    if not wanted:
        return "noop", {"written_sidecars": []}

    staged: dict[str, bytes] = {}
    for member in sorted(wanted):
        data = codec.read_member_bounded(archive_path, member, max_bytes=_MAX_SIDECAR_BYTES)
        if data is not None:
            staged[member] = data

    # Discard staged bytes if any same-ID archive changed while reading.
    if any(_file_stamp(p) != st for p, st in before_stamps.items()):
        return "skipped_source_changed", {}

    written: list[str] = []
    skipped_existing: list[str] = []
    for member, data in staged.items():
        if _publish_bytes_exclusive(store, f"{session_id}.{member}", data):
            written.append(member)
        else:
            skipped_existing.append(member)

    if written:
        return "applied", {
            "written_sidecars": written,
            "skipped_existing": skipped_existing,
        }
    return "noop", {"written_sidecars": [], "skipped_existing": skipped_existing}


def _repack_wrapped_archive_apply(
    archive_path: Path,
    session_id: str,
    *,
    now_ns: int,
    min_settle_ns: int,
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    store = existing_real_directory(archive_path.parent)
    if store is None:
        return "skipped_unsafe", {}
    before_stamp = _file_stamp(archive_path)
    if before_stamp is None:
        return "skipped_missing_or_unsafe", {}
    if before_stamp[3] > (now_ns - min_settle_ns):
        return "skipped_not_settled", {"reason": "recently_modified"}

    codec = sessions.codec_for_archive(archive_path)
    raw_digests = codec.member_digests(archive_path)
    wrap_prefix = detect_archive_wrapper_prefix(raw_digests.keys(), session_id)
    if not wrap_prefix:
        return "noop", {}

    expected_digests = {
        k[len(wrap_prefix) :]: v for k, v in raw_digests.items() if k.startswith(wrap_prefix)
    }

    stage_parent = Path(
        tempfile.mkdtemp(dir=str(store), prefix=f".repack-{session_id}-")
    )
    tmp_archive = store / f".{archive_path.name}.repack.{os.getpid()}.tmp"
    try:
        # Use the codec's own bounded, verified extractor so wrapped archives
        # obey identical ZIP/TAR security & byte limits as canonical ones.
        codec.extract_all(archive_path, stage_parent)
        inner_dir = stage_parent / session_id
        if existing_real_directory(inner_dir) is None:
            return "error_digest_mismatch", {"reason": "missing_wrapped_root"}
        codec.archive_dir(inner_dir, tmp_archive)
        verified_digests = codec.member_digests(tmp_archive)
        if verified_digests != expected_digests:
            return "error_digest_mismatch", {}
        if on_before_retire is not None:
            on_before_retire("repack_wrapped_archive", archive_path)
        if _file_stamp(archive_path) != before_stamp:
            return "skipped_source_changed", {}
        with publication_directory(store, create=False) as pub:
            pub.replace(tmp_archive.name, archive_path.name)
        sc_outcome, sc_details = _extract_missing_sidecars_apply(archive_path, session_id)
        return "applied", {
            "members": len(verified_digests),
            "events_sha256": verified_digests[sessions.EVENTS_MEMBER].sha256,
            "sidecar_outcome": sc_outcome,
            "extracted_sidecars": sc_details.get("written_sidecars", []),
        }
    finally:
        with suppress(OSError):
            if tmp_archive.exists():
                tmp_archive.unlink()
        shutil.rmtree(stage_parent, ignore_errors=True)


def _retire_identical_live_overlap_apply(
    live_dir: Path,
    archived_root: Path,
    session_id: str,
    *,
    now_ns: int,
    min_settle_ns: int,
    ignore_stale_locks: bool,
    writers_quiesced: bool,
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    if not writers_quiesced:
        return "skipped_writers_not_quiesced", {"reason": "writers_not_quiesced"}
    if existing_real_directory(archived_root) is None:
        return "skipped_unsafe", {}
    try:
        require_disposable_tree(live_dir)
    except WorktreeStatePreservationError as exc:
        return "skipped_worktree_state_protected", {"reason": str(exc)}

    before_stamps, has_unsafe, locks = _snapshot_tree(live_dir)
    if has_unsafe or not before_stamps:
        return "skipped_unsafe", {}
    settled, settle_reason = _tree_is_settled(
        before_stamps,
        locks,
        now_ns=now_ns,
        min_settle_ns=min_settle_ns,
        ignore_stale_locks=ignore_stale_locks,
    )
    if not settled:
        return "skipped_not_settled", {"reason": settle_reason}

    # Verify EVERY registered archive for session_id is readable and agrees.
    agree, arc_paths, arc_digests = _verify_all_archives_agree(archived_root, session_id)
    if not agree or not arc_paths:
        return "skipped_conflict", {"reason": "archive_set_disagrees_or_unreadable"}
    arc_before_stamps = {p: _file_stamp(p) for p in arc_paths}
    if any(st is None for st in arc_before_stamps.values()):
        return "skipped_archive_missing", {}

    live_digests = _hash_live_tree(live_dir, before_stamps)
    comparable_live = {
        k: v
        for k, v in live_digests.items()
        if not (ignore_stale_locks and _is_inuse_lock(k))
    }
    if (
        sessions.EVENTS_MEMBER not in comparable_live
        or any(arc_digests.get(k) != v for k, v in comparable_live.items())
    ):
        return "skipped_conflict", {}

    if on_before_retire is not None:
        on_before_retire("retire_identical_live_overlap", live_dir)

    after_stamps, after_unsafe, _ = _snapshot_tree(live_dir)
    current_arcs = _archive_set_for_id(archived_root, session_id)
    arcs_unchanged = current_arcs == arc_paths and all(
        _file_stamp(p) == st for p, st in arc_before_stamps.items()
    )
    if after_unsafe or after_stamps != before_stamps or not arcs_unchanged:
        return "skipped_source_changed", {}

    shutil.rmtree(live_dir)
    return "applied", {
        "verified_archives": [p.name for p in arc_paths],
        "retired_files": len(before_stamps),
        "events_sha256": arc_digests[sessions.EVENTS_MEMBER].sha256,
    }


def _prune_orphan_sidecar_apply(
    sidecar_path: Path,
    *,
    now_ns: int,
    min_settle_ns: int,
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    store = existing_real_directory(sidecar_path.parent)
    if store is None:
        return "skipped_unsafe", {}
    parsed = _parse_sidecar_filename(sidecar_path.name)
    if parsed is None:
        return "skipped_invalid", {}
    sid, member = parsed
    if member not in PRUNABLE_ORPHAN_SIDECARS:
        return "skipped_evidence_preserved", {"member": member}

    before_stamp = _file_stamp(sidecar_path)
    if before_stamp is None:
        return "skipped_missing_or_unsafe", {}
    if before_stamp[3] > (now_ns - min_settle_ns):
        return "skipped_not_settled", {"reason": "recently_modified"}
    if _archive_set_for_id(store, sid):
        return "skipped_archive_present", {}
    if on_before_retire is not None:
        on_before_retire("prune_orphan_sidecars", sidecar_path)
    with publication_directory(store, create=False) as pub:
        if _archive_set_for_id(store, sid):
            return "skipped_archive_present", {}
        if _file_stamp(sidecar_path) != before_stamp:
            return "skipped_source_changed", {}
        pub.unlink(sidecar_path.name)
    return "applied", {"size": before_stamp[2], "member": member}


def normalize_corpus(
    root: Path,
    *,
    apply: bool = False,
    source_filter: str | None = None,
    actions: Iterable[str] | None = None,
    min_settle_hours: float = DEFAULT_MIN_SETTLE_HOURS,
    ignore_stale_locks: bool = False,
    writers_quiesced: bool = False,
    journal_path: Path | None = None,
    now_epoch: float | None = None,
    on_before_retire: BeforeRetireHook | None = None,
) -> dict[str, Any]:
    """Plan (``apply=False``) or execute (``apply=True``) safe corpus normalization."""
    min_settle_ns = validate_min_settle_hours(min_settle_hours)
    resolved = root.expanduser().resolve()
    selected_actions = set(NORMALIZE_ACTIONS) if actions is None else set(actions)
    unknown = sorted(selected_actions - set(NORMALIZE_ACTIONS))
    if unknown:
        raise ValueError(
            f"unknown normalize actions: {', '.join(unknown)} "
            f"(known: {', '.join(NORMALIZE_ACTIONS)})"
        )

    effective_now = now_epoch if now_epoch is not None else time.time()
    now_ns = int(effective_now * 1_000_000_000)

    effective_journal = (
        journal_path.expanduser().resolve()
        if journal_path is not None
        else (resolved / DEFAULT_JOURNAL_FILENAME)
    )

    journal: _DurableJournal | None = None
    if apply:
        # Open and validate the audit journal BEFORE reading or mutating any source.
        journal = _DurableJournal(effective_journal)
        journal.open()

    try:
        audit = audit_corpus(
            resolved,
            source_filter=source_filter,
            min_settle_hours=min_settle_hours,
            ignore_stale_locks=ignore_stale_locks,
            writers_quiesced=writers_quiesced,
            now_epoch=effective_now,
        )

        operations: list[dict[str, Any]] = []
        outcome_counts: Counter[str] = Counter()

        for finding in audit["findings"]:
            action = finding.get("action")
            if not action or action not in selected_actions:
                continue
            source_key = str(finding["source_key"])
            session_id = finding.get("session_id")
            target = Path(finding["path"])

            if not apply:
                if finding.get("settled", True):
                    outcome = "planned"
                elif finding.get("settle_reason") == "writers_not_quiesced":
                    outcome = "would_skip_writers_not_quiesced"
                else:
                    outcome = "would_skip_not_settled"
                op = {
                    "timestamp": _utcnow_iso(),
                    "action": action,
                    "source_key": source_key,
                    "session_id": session_id,
                    "path": str(target),
                    "outcome": outcome,
                    "details": finding.get("details", {}),
                }
                operations.append(op)
                outcome_counts[outcome] += 1
                continue

            if journal is None:
                raise RuntimeError("normalization journal is not open")
            journal.write({
                "phase": "intent",
                "timestamp": _utcnow_iso(),
                "action": action,
                "source_key": source_key,
                "session_id": session_id,
                "path": str(target),
            })

            try:
                source_root = _source_root_for_target(resolved, source_key)
                lock_file = source_root / _SOURCE_RESCUE_LOCK
                with sync_lock(lock_file, timeout=5, wait=False) as acquired:
                    if not acquired:
                        outcome, details = "skipped_writer_busy", {"lock": str(lock_file)}
                    elif action == "extract_missing_sidecars":
                        outcome, details = _extract_missing_sidecars_apply(target, str(session_id))
                    elif action == "repack_wrapped_archive":
                        outcome, details = _repack_wrapped_archive_apply(
                            target,
                            str(session_id),
                            now_ns=now_ns,
                            min_settle_ns=min_settle_ns,
                            on_before_retire=on_before_retire,
                        )
                    elif action == "retire_identical_live_overlap":
                        outcome, details = _retire_identical_live_overlap_apply(
                            target,
                            source_root / "archived",
                            str(session_id),
                            now_ns=now_ns,
                            min_settle_ns=min_settle_ns,
                            ignore_stale_locks=ignore_stale_locks,
                            writers_quiesced=writers_quiesced,
                            on_before_retire=on_before_retire,
                        )
                    elif action == "prune_orphan_sidecars":
                        outcome, details = _prune_orphan_sidecar_apply(
                            target,
                            now_ns=now_ns,
                            min_settle_ns=min_settle_ns,
                            on_before_retire=on_before_retire,
                        )
                    else:
                        outcome, details = "skipped_unknown_action", {}
            except (
                OSError, ValueError, tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError,
            ) as exc:
                outcome = "error"
                details = {"error": str(exc)}

            op = {
                "phase": "outcome",
                "timestamp": _utcnow_iso(),
                "action": action,
                "source_key": source_key,
                "session_id": session_id,
                "path": str(target),
                "outcome": outcome,
                "details": details,
            }
            journal.write(op)
            operations.append(op)
            outcome_counts[outcome] += 1

        return {
            "schema": CORPUS_NORMALIZE_SCHEMA,
            "version": CORPUS_SCHEMA_VERSION,
            "root": str(resolved),
            "mode": "apply" if apply else "dry-run",
            "journal_path": str(effective_journal) if apply else None,
            "min_settle_hours": min_settle_hours,
            "ignore_stale_locks": ignore_stale_locks,
            "writers_quiesced": writers_quiesced,
            "selected_actions": sorted(selected_actions),
            "audit_finding_counts": audit["finding_counts"],
            "outcome_counts": dict(sorted(outcome_counts.items())),
            "operations": operations,
            "errors": audit["errors"],
        }
    finally:
        if journal is not None:
            journal.close()
