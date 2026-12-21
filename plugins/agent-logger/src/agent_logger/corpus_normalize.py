"""Opt-in settled-source corpus layout normalization and append-only audit journal.

:func:`normalize_corpus` defaults to ``apply=False`` (dry-run). When
``apply=True``, every mutation enforces:

- A dedicated, validated, pre-opened append-only JSONL journal outside managed
  session stores, with durable parent-directory sync on creation and durable
  ``"intent"`` / ``"outcome"`` records around each operation.
- Per-source publisher lock coordination (``.session-sync-rescue.lock``) and
  explicit ``writers_quiesced=True`` opt-in for destructive/replacing actions
  (``repack_wrapped_archive`` and ``retire_identical_live_overlap``).
- Settled-source age verification (``min_settle_hours``).
- Pre-hash capture of all same-ID archive paths and stamps, all-archive
  agreement, and sidecar agreement before retiring a live copy.
- Private staging, file-mode preservation, and ``fsync`` before atomic
  replacement when repacking wrapped archives (never widening permissions).
- Exclusive, non-overwriting atomic sidecar publication.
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
from agent_logger.analytics_io import detect_archive_wrapper_prefix
from agent_logger.corpus_audit import (
    _MAX_SIDECAR_BYTES,
    _archive_set_for_id,
    _file_stamp,
    _hash_live_tree,
    _is_inuse_lock,
    _sidecars_agree_with_archive,
    _snapshot_and_verify_archives,
    _snapshot_tree,
    _tree_is_settled,
    _utcnow_iso,
    validate_min_settle_hours,
)
from agent_logger.corpus_audit import CORPUS_AUDIT_SCHEMA as CORPUS_AUDIT_SCHEMA
from agent_logger.corpus_audit import CORPUS_JOURNAL_SCHEMA as CORPUS_JOURNAL_SCHEMA
from agent_logger.corpus_audit import CORPUS_NORMALIZE_SCHEMA as CORPUS_NORMALIZE_SCHEMA
from agent_logger.corpus_audit import CORPUS_SCHEMA_VERSION as CORPUS_SCHEMA_VERSION
from agent_logger.corpus_audit import DEFAULT_JOURNAL_FILENAME as DEFAULT_JOURNAL_FILENAME
from agent_logger.corpus_audit import DEFAULT_MIN_SETTLE_HOURS as DEFAULT_MIN_SETTLE_HOURS
from agent_logger.corpus_audit import EXTRACTABLE_SIDECARS as EXTRACTABLE_SIDECARS
from agent_logger.corpus_audit import KNOWN_HOUSEKEEPING_DIRS as KNOWN_HOUSEKEEPING_DIRS
from agent_logger.corpus_audit import NORMALIZE_ACTIONS as NORMALIZE_ACTIONS
from agent_logger.corpus_audit import audit_corpus as audit_corpus
from agent_logger.sync.lock import sync_lock
from agent_logger.sync.provenance import (
    existing_real_directory,
    fsync_directory,
    is_link_or_reparse,
)
from agent_logger.sync.publication_directory import publication_directory
from agent_logger.sync.worktree_state_preservation import (
    WorktreeStatePreservationError,
    require_disposable_tree,
)

BeforeRetireHook = Callable[[str, Path], None]
_SOURCE_RESCUE_LOCK = ".session-sync-rescue.lock"
_FORBIDDEN_JOURNAL_COMPONENTS = frozenset({"session-state", "archived", "provenance", "logs"})


def _validate_journal_location(journal_path: Path, corpus_root: Path) -> None:
    """Reject journal paths pointing into managed stores or through symlinks."""
    if any(p.casefold() in _FORBIDDEN_JOURNAL_COMPONENTS for p in journal_path.parts):
        raise ValueError(
            f"normalization journal must live outside managed session stores: {journal_path}"
        )
    parent = existing_real_directory(journal_path.parent)
    if parent is None:
        raise OSError(f"journal parent is not a real directory: {journal_path.parent}")
    # Prevent pointing directly at a corpus file other than the dedicated root journal.
    try:
        rel = journal_path.relative_to(corpus_root)
    except ValueError:
        rel = None
    if rel is not None and len(rel.parts) > 1:
        raise ValueError(
            f"normalization journal inside corpus must sit at the corpus root: {journal_path}"
        )


def _verify_existing_journal_content(path: Path) -> None:
    """Refuse to append to an existing non-empty file that is not a normalization journal."""
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw in enumerate(fh, 1):
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"existing file is not a normalization journal ({path}:{line_no})"
                ) from exc
            if (
                not isinstance(obj, dict)
                or obj.get("schema") != CORPUS_JOURNAL_SCHEMA
                or obj.get("phase") not in ("intent", "outcome")
            ):
                raise ValueError(
                    f"existing file is not a normalization journal ({path}:{line_no})"
                )


class _DurableJournal:
    """Pre-opened, validated, no-follow, fsync-per-record JSONL normalization journal."""

    def __init__(self, path: Path, corpus_root: Path) -> None:
        self.path = path
        self.corpus_root = corpus_root
        self._fh: TextIO | None = None

    def open(self) -> None:
        _validate_journal_location(self.path, self.corpus_root)
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            pass
        else:
            if is_link_or_reparse(self.path, info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise OSError(f"journal path is not a regular file: {self.path}")
            _verify_existing_journal_content(self.path)

        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                raise OSError(f"journal path is not a regular file: {self.path}")
            os.fsync(fd)
            fsync_directory(self.path.parent)
            self._fh = os.fdopen(fd, "a", encoding="utf-8", newline="\n")
        except BaseException:
            os.close(fd)
            raise

    def write(self, entry: dict[str, Any]) -> None:
        if self._fh is None:
            raise RuntimeError("normalization journal is not open")
        payload = {"schema": CORPUS_JOURNAL_SCHEMA, **entry}
        self._fh.write(json.dumps(payload, sort_keys=True, ensure_ascii=True) + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def close(self) -> None:
        if self._fh is not None:
            with suppress(OSError):
                self._fh.close()
            self._fh = None


def _publish_bytes_exclusive(store: Path, filename: str, data: bytes) -> bool:
    """Atomically publish *filename* inside *store* only if absent (never overwrite)."""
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

    # Capture full archive set and stamps BEFORE hashing.
    agree, arc_paths, before_stamps, _ = _snapshot_and_verify_archives(store, session_id)
    if not agree or archive_path not in arc_paths:
        return "skipped_conflict", {"reason": "archive_set_disagrees_or_unreadable"}

    codec = sessions.codec_for_archive(archive_path)
    wanted = {m for m in EXTRACTABLE_SIDECARS if _file_stamp(store / f"{session_id}.{m}") is None}
    if not wanted:
        return "noop", {"written_sidecars": []}

    staged: dict[str, bytes] = {}
    for member in sorted(wanted):
        data = codec.read_member_bounded(archive_path, member, max_bytes=_MAX_SIDECAR_BYTES)
        if data is not None:
            staged[member] = data

    # Re-verify archive set (including newly added formats) and stamps before publishing.
    if _archive_set_for_id(store, session_id) != arc_paths or any(
        _file_stamp(p) != st for p, st in before_stamps.items()
    ):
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


def _copy_private_synced_temp(
    src_file: Path, store: Path, prefix: str, target_mode: int
) -> Path:
    """Copy *src_file* into a private (0600 -> *target_mode*) fsynced temp file in *store*."""
    fd, tmp_name = tempfile.mkstemp(dir=str(store), prefix=prefix, suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as out_fh, src_file.open("rb") as in_fh:
            shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
            out_fh.flush()
            os.fsync(out_fh.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, target_mode)
            reopened = os.open(tmp_path, os.O_RDONLY)
            try:
                os.fsync(reopened)
            finally:
                os.close(reopened)
        return tmp_path
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def _repack_wrapped_archive_apply(
    archive_path: Path,
    session_id: str,
    *,
    now_ns: int,
    min_settle_ns: int,
    writers_quiesced: bool,
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    if not writers_quiesced:
        return "skipped_writers_not_quiesced", {"reason": "writers_not_quiesced"}
    store = existing_real_directory(archive_path.parent)
    if store is None:
        return "skipped_unsafe", {}
    before_stamp = _file_stamp(archive_path)
    if before_stamp is None:
        return "skipped_missing_or_unsafe", {}
    if before_stamp[3] > (now_ns - min_settle_ns):
        return "skipped_not_settled", {"reason": "recently_modified"}
    orig_mode = stat.S_IMODE(archive_path.lstat().st_mode) & 0o777

    codec = sessions.codec_for_archive(archive_path)
    raw_digests = codec.member_digests(archive_path)
    wrap_prefix = detect_archive_wrapper_prefix(raw_digests.keys(), session_id)
    if not wrap_prefix:
        return "noop", {}

    expected_digests = {
        k[len(wrap_prefix) :]: v for k, v in raw_digests.items() if k.startswith(wrap_prefix)
    }

    # Build the repacked archive inside a private (0700) staging directory so
    # intermediate TAR/ZIP writes never widen transcript permissions in `store`.
    stage_parent = Path(
        tempfile.mkdtemp(dir=str(store), prefix=f".repack-{session_id}-")
    )
    publish_tmp: Path | None = None
    try:
        extract_dir = stage_parent / "extract"
        extract_dir.mkdir(mode=0o700)
        codec.extract_all(archive_path, extract_dir)
        inner_dir = extract_dir / session_id
        if existing_real_directory(inner_dir) is None:
            return "error_digest_mismatch", {"reason": "missing_wrapped_root"}
        private_archive = stage_parent / f"repacked{codec.suffix}"
        codec.archive_dir(inner_dir, private_archive)
        verified_digests = codec.member_digests(private_archive)
        if verified_digests != expected_digests:
            return "error_digest_mismatch", {}
        publish_tmp = _copy_private_synced_temp(
            private_archive, store, f".{archive_path.name}.repack.", orig_mode
        )
        if on_before_retire is not None:
            on_before_retire("repack_wrapped_archive", archive_path)
        if _file_stamp(archive_path) != before_stamp:
            return "skipped_source_changed", {}
        with publication_directory(store, create=False) as pub:
            pub.replace(publish_tmp.name, archive_path.name)
            publish_tmp = None
        return "applied", {
            "members": len(verified_digests),
            "events_sha256": verified_digests[sessions.EVENTS_MEMBER].sha256,
        }
    finally:
        if publish_tmp is not None:
            with suppress(OSError):
                publish_tmp.unlink()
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

    # Capture full archive set + stamps BEFORE hashing, verify all agree & stay stable.
    agree, arc_paths, arc_before_stamps, arc_digests = _snapshot_and_verify_archives(
        archived_root, session_id
    )
    if not agree or not arc_paths:
        return "skipped_conflict", {"reason": "archive_set_disagrees_or_unreadable"}

    # Verify adjacent sidecars preferred by sessions.read_member also match.
    sidecars_ok, sc_mismatches, sc_before_stamps = _sidecars_agree_with_archive(
        archived_root, session_id, arc_digests
    )
    if not sidecars_ok:
        return "skipped_conflict", {
            "reason": "archive_sidecar_disagreement",
            "mismatched_sidecars": sc_mismatches,
        }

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
    sidecars_unchanged = all(
        _file_stamp(p) == st for p, st in sc_before_stamps.items()
    ) and all(
        _file_stamp(archived_root / f"{session_id}.{m}") is None
        for m in sessions.SIDECAR_MEMBERS
        if (archived_root / f"{session_id}.{m}") not in sc_before_stamps
    )
    if (
        after_unsafe
        or after_stamps != before_stamps
        or not arcs_unchanged
        or not sidecars_unchanged
    ):
        return "skipped_source_changed", {}

    shutil.rmtree(live_dir)
    return "applied", {
        "verified_archives": [p.name for p in arc_paths],
        "retired_files": len(before_stamps),
        "events_sha256": arc_digests[sessions.EVENTS_MEMBER].sha256,
    }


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
    if actions is None:
        selected_actions = set(NORMALIZE_ACTIONS)
    else:
        selected_actions = set(actions)
        if not selected_actions:
            raise ValueError("actions must select at least one action when provided")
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
        journal = _DurableJournal(effective_journal, resolved)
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
                            writers_quiesced=writers_quiesced,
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
