"""Opt-in settled-source corpus layout normalization and append-only audit journal.

:func:`normalize_corpus` defaults to ``apply=False`` (dry-run). When
``apply=True``, every mutation enforces:

- A dedicated, validated, newline-terminated, pre-opened append-only JSONL
  journal outside managed session stores, synced via a native directory
  durability barrier (POSIX ``fsync`` / Windows ``FlushFileBuffers``) before
  any mutation, recording durable ``"intent"`` and ``"outcome"`` entries.
- ``ordinary_publication`` guards on archive and sidecar writes plus
  ``require_disposable_tree`` on live retirement so typed ``worktree-state``
  collections are never entered or modified.
- Per-source publisher lock coordination (``.session-sync-rescue.lock``) and
  explicit ``writers_quiesced=True`` opt-in for destructive/replacing actions
  (``repack_wrapped_archive`` and ``retire_identical_live_overlap``).
- Settled-source age verification (``min_settle_hours``).
- Pre-hash capture of all same-ID archive paths and stamps, all-archive
  agreement (wrapper-normalized for repack; canonical for repair/retirement),
  bidirectional live/archive equality, adjacent sidecar agreement, and
  surviving-archive + parent-directory flush before deleting any live copy.
- Private staging (Windows owner-only DACL / POSIX 0700), original permission
  and Windows DACL preservation, and ``fsync`` before atomic replacement.
- Exclusive, non-overwriting atomic sidecar publication.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import sys
import tarfile
import time
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import ExitStack, nullcontext, suppress
from pathlib import Path
from typing import Any, TextIO

from agent_logger import sessions
from agent_logger.analytics_archive_io import (
    MAX_USAGE_EVIDENCE_BYTES,
    META_MEMBER_LIMITS,
)
from agent_logger.analytics_io import detect_archive_wrapper_prefix
from agent_logger.chronicle.source import _has_active_replacement
from agent_logger.corpus_audit import (
    CORPUS_AUDIT_SCHEMA as CORPUS_AUDIT_SCHEMA,
)
from agent_logger.corpus_audit import (
    CORPUS_SCHEMA_VERSION as CORPUS_SCHEMA_VERSION,
)
from agent_logger.corpus_audit import (
    DEFAULT_MIN_SETTLE_HOURS as DEFAULT_MIN_SETTLE_HOURS,
)
from agent_logger.corpus_audit import (
    EXTRACTABLE_SIDECARS as EXTRACTABLE_SIDECARS,
)
from agent_logger.corpus_audit import (
    KNOWN_HOUSEKEEPING_DIRS as KNOWN_HOUSEKEEPING_DIRS,
)
from agent_logger.corpus_audit import (
    _utcnow_iso,
    validate_min_settle_hours,
)
from agent_logger.corpus_audit import (
    audit_corpus as audit_corpus,
)
from agent_logger.corpus_audit_fs import (
    ArchivedStoreIndex,
)
from agent_logger.corpus_audit_fs import (
    archive_set_for_id as _archive_set_for_id,
)
from agent_logger.corpus_audit_fs import (
    file_stamp as _file_stamp,
)
from agent_logger.corpus_audit_fs import (
    hash_live_tree as _hash_live_tree,
)
from agent_logger.corpus_audit_fs import (
    is_inuse_lock as _is_inuse_lock,
)
from agent_logger.corpus_audit_fs import (
    parse_sidecar_filename as _parse_sidecar_filename,
)
from agent_logger.corpus_audit_fs import (
    raw_file_hashes as _raw_file_hashes,
)
from agent_logger.corpus_audit_fs import (
    read_present_sidecars_bounded as _read_present_sidecars_bounded,
)
from agent_logger.corpus_audit_fs import (
    serialize_stamps as _serialize_stamps,
)
from agent_logger.corpus_audit_fs import (
    sidecar_paths_for_id as _sidecar_paths_for_id,
)
from agent_logger.corpus_audit_fs import (
    sidecars_agree_with_archive_hashed as _sidecars_agree_with_archive,
)
from agent_logger.corpus_audit_fs import (
    snapshot_and_verify_archives as _snapshot_and_verify_archives,
)
from agent_logger.corpus_audit_fs import (
    snapshot_tree as _snapshot_tree,
)
from agent_logger.corpus_audit_fs import (
    tree_is_settled as _tree_is_settled,
)
from agent_logger.corpus_platform import (
    copy_windows_owner_and_dacl as _copy_windows_dacl,
)
from agent_logger.corpus_platform import flush_regular_file as _flush_regular_file
from agent_logger.corpus_platform import (
    platform_supports_acl_preservation as platform_supports_acl_preservation,
)
from agent_logger.corpus_platform import preserve_posix_access as _preserve_posix_access
from agent_logger.corpus_platform import publish_bytes_exclusive as _publish_bytes_exclusive
from agent_logger.corpus_platform import remove_retired_tree as _remove_retired_tree
from agent_logger.corpus_platform import sync_directory_durable as _sync_directory_durable
from agent_logger.sync.lock import sync_lock
from agent_logger.sync.provenance import (
    existing_real_directory,
    is_link_or_reparse,
)
from agent_logger.sync.publication_directory import publication_directory
from agent_logger.sync.worktree_state_namespace import ordinary_publication
from agent_logger.sync.worktree_state_preservation import (
    WorktreeStatePreservationError,
    require_disposable_tree,
)
from agent_logger.usage_ledger import usage_evidence_shard_number

CORPUS_NORMALIZE_SCHEMA = "agent-logger.corpus-normalize"
CORPUS_JOURNAL_SCHEMA = "agent-logger.corpus-normalize-journal"
DEFAULT_JOURNAL_FILENAME = ".corpus-normalize-journal.jsonl"
NORMALIZE_ACTIONS: tuple[str, ...] = (
    "extract_missing_sidecars",
    "repack_wrapped_archive",
    "retire_identical_live_overlap",
)

BeforeRetireHook = Callable[[str, Path], None]
_SOURCE_RESCUE_LOCK = ".session-sync-rescue.lock"
_FORBIDDEN_JOURNAL_COMPONENTS = frozenset({"session-state", "archived", "provenance", "logs"})
_FORBIDDEN_JOURNAL_SUFFIXES = (
    ".tar.gz",
    ".zip",
    ".workspace.yaml",
    ".origin.json",
    ".review-annotations.json",
    ".usage-evidence.json",
    ".db",
    ".db-wal",
    ".db-shm",
)
_FORBIDDEN_JOURNAL_NAMES = frozenset({
    "events.jsonl",
    "workspace.yaml",
    "origin.json",
    "review-annotations.json",
    "usage-evidence.json",
    "sync-meta.json",
    ".archive-source.json",
})


def _validate_journal_location(journal_path: Path, corpus_root: Path) -> None:
    """Reject journal paths pointing into managed stores, corpus files, or symlinks."""
    if any(p.casefold() in _FORBIDDEN_JOURNAL_COMPONENTS for p in journal_path.parts):
        raise ValueError(
            f"normalization journal must live outside managed session stores: {journal_path}"
        )
    low_name = journal_path.name.casefold()
    if (
        low_name in _FORBIDDEN_JOURNAL_NAMES
        or any(low_name.endswith(suf) for suf in _FORBIDDEN_JOURNAL_SUFFIXES)
        or _parse_sidecar_filename(journal_path.name, case_insensitive=True) is not None
    ):
        raise ValueError(
            f"normalization journal cannot target a session or archive artifact: {journal_path}"
        )
    parent = existing_real_directory(journal_path.parent)
    if parent is None:
        raise OSError(f"journal parent is not a real directory: {journal_path.parent}")
    try:
        rel = journal_path.relative_to(corpus_root)
    except ValueError:
        rel = None
    if rel is not None and len(rel.parts) > 1:
        raise ValueError(
            f"normalization journal inside corpus must sit at the corpus root: {journal_path}"
        )


def _verify_existing_journal_content(path: Path) -> None:
    """Stream-validate an existing journal without loading its full history into RAM."""
    saw_any = False
    last_ended_nl = True
    with path.open("rb") as fh:
        for line_no, raw_line in enumerate(fh, 1):
            saw_any = True
            last_ended_nl = raw_line.endswith(b"\n")
            try:
                text = raw_line.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError(
                    f"existing file is not a UTF-8 normalization journal: {path}"
                ) from exc
            stripped = text.strip()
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
    if saw_any and not last_ended_nl:
        raise ValueError(f"existing normalization journal lacks trailing newline: {path}")


class _DurableJournal:
    """Pre-opened, validated, ordinary-publication-guarded JSONL normalization journal."""

    def __init__(self, path: Path, corpus_root: Path) -> None:
        self.path = path
        self.corpus_root = corpus_root
        self._fh: TextIO | None = None
        self._stack = ExitStack()

    def open(self) -> None:
        _validate_journal_location(self.path, self.corpus_root)
        admitted = self._stack.enter_context(
            ordinary_publication(self.path.parent, self.path.name)
        )
        if admitted is None:
            self._stack.close()
            raise WorktreeStatePreservationError(
                "normalization journal would enter a retained worktree-state "
                f"collection: {self.path}"
            )
        try:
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
                _sync_directory_durable(self.path.parent)
                self._fh = os.fdopen(fd, "a", encoding="utf-8", newline="\n")
            except BaseException:
                os.close(fd)
                raise
        except BaseException:
            self._stack.close()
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
        self._stack.close()


def _owned_dir_op(
    store_index: ArchivedStoreIndex | None, directory: Path
) -> Any:
    if store_index is not None and store_index.root == directory:
        return store_index.owned_dir_mutation()
    return nullcontext()


def _source_root_for_target(corpus_root: Path, source_key: str) -> Path:
    parts = source_key.split("/")
    candidate = corpus_root.joinpath(*parts)
    real = existing_real_directory(candidate)
    if real is None:
        raise OSError(f"source root is missing or unsafe: {candidate}")
    return real


def _extract_missing_sidecars_apply(
    archive_path: Path,
    source_root: Path,
    session_id: str,
    *,
    now_ns: int,
    min_settle_ns: int,
    writers_quiesced: bool,
    audit_stamps: dict[str, Any] | None = None,
    store_index: ArchivedStoreIndex | None = None,
) -> tuple[str, dict[str, Any]]:
    if not platform_supports_acl_preservation():
        return "skipped_permissions_not_preservable", {
            "reason": "platform_acl_preservation_unsupported"
        }
    if not writers_quiesced:
        return "skipped_writers_not_quiesced", {"reason": "writers_not_quiesced"}
    if _has_active_replacement(source_root):
        return "skipped_not_settled", {"reason": "pending_replacement_recovery"}
    store = existing_real_directory(archive_path.parent)
    if store is None:
        return "skipped_unsafe", {}

    with ordinary_publication(store, archive_path.name) as admitted:
        if admitted is None:
            return "skipped_worktree_state_protected", {
                "reason": "store overlaps retained worktree-state collection"
            }

        capture_raw = sys.platform == "win32"
        agree, arc_paths, before_stamps, verified_digests, arc_before_hashes = (
            _snapshot_and_verify_archives(
                admitted,
                session_id,
                capture_raw_hashes=capture_raw,
                store_index=store_index,
            )
        )
        if not agree or archive_path not in arc_paths:
            return "skipped_conflict", {"reason": "archive_set_disagrees_or_unreadable"}
        if any(st[3] > (now_ns - min_settle_ns) for st in before_stamps.values()):
            return "skipped_not_settled", {"reason": "recently_modified"}
        if (
            isinstance(audit_stamps, dict)
            and "archives" in audit_stamps
            and _serialize_stamps(before_stamps) != audit_stamps["archives"]
        ):
            return "skipped_source_changed", {"reason": "changed_since_audit"}

        codec = sessions.codec_for_archive(archive_path)
        existing_sc = _sidecar_paths_for_id(
            admitted, session_id, store_index=store_index
        )
        wanted = {
            m
            for m in EXTRACTABLE_SIDECARS
            if m not in existing_sc and m in verified_digests
        }
        if not wanted:
            return "noop", {"written_sidecars": []}

        per_member_limits = {
            m: META_MEMBER_LIMITS.get(m, MAX_USAGE_EVIDENCE_BYTES) for m in wanted
        }
        for member, limit in per_member_limits.items():
            if verified_digests[member].size > limit:
                raise ValueError(
                    f"{member} exceeds byte budget "
                    f"({verified_digests[member].size} > {limit}): {archive_path}"
                )

        staged = _read_present_sidecars_bounded(
            codec, archive_path, wanted, per_member_limits
        )

        if (
            _archive_set_for_id(admitted, session_id, store_index=store_index) != arc_paths
            or any(_file_stamp(p) != st for p, st in before_stamps.items())
            or (capture_raw and _raw_file_hashes(arc_paths) != arc_before_hashes)
        ):
            return "skipped_source_changed", {}

        written: list[str] = []
        skipped_existing: list[str] = []
        for member, data in staged.items():
            sc_name = f"{session_id}.{member}"
            with _owned_dir_op(store_index, admitted):
                pub_state, did_create = _publish_bytes_exclusive(
                    admitted, sc_name, data, access_source=archive_path
                )
            if pub_state == "permissions_not_preservable":
                return "skipped_permissions_not_preservable", {
                    "reason": "cannot_preserve_archive_read_access",
                    "written_sidecars": written,
                }
            if did_create:
                written.append(member)
                if store_index is not None and store_index.root == admitted:
                    store_index.record_published_sidecar(
                        session_id, member, admitted / sc_name
                    )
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
    source_root: Path,
    session_id: str,
    *,
    now_ns: int,
    min_settle_ns: int,
    writers_quiesced: bool,
    audit_stamps: dict[str, Any] | None = None,
    store_index: ArchivedStoreIndex | None = None,
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    if not platform_supports_acl_preservation():
        return "skipped_permissions_not_preservable", {
            "reason": "platform_acl_preservation_unsupported"
        }
    if not writers_quiesced:
        return "skipped_writers_not_quiesced", {"reason": "writers_not_quiesced"}
    if _has_active_replacement(source_root):
        return "skipped_not_settled", {"reason": "pending_replacement_recovery"}
    store = existing_real_directory(archive_path.parent)
    if store is None:
        return "skipped_unsafe", {}

    with ordinary_publication(store, archive_path.name) as admitted:
        if admitted is None:
            return "skipped_worktree_state_protected", {
                "reason": "store overlaps retained worktree-state collection"
            }

        # Capture raw hashes (Windows) and compare ALL same-ID archives
        # (wrapper-normalized) BEFORE repacking.
        capture_raw = sys.platform == "win32"
        agree, arc_paths, before_stamps, expected_digests, arc_before_hashes = (
            _snapshot_and_verify_archives(
                admitted,
                session_id,
                allow_wrapped=True,
                capture_raw_hashes=capture_raw,
                store_index=store_index,
            )
        )
        if not agree or archive_path not in arc_paths:
            return "skipped_conflict", {"reason": "archive_set_disagrees_or_unreadable"}
        if (
            isinstance(audit_stamps, dict)
            and "archives" in audit_stamps
            and _serialize_stamps(before_stamps) != audit_stamps["archives"]
        ):
            return "skipped_source_changed", {"reason": "changed_since_audit"}

        before_stamp = before_stamps[archive_path]
        if before_stamp[3] > (now_ns - min_settle_ns):
            return "skipped_not_settled", {"reason": "recently_modified"}

        stem = sessions.archive_stem(archive_path) or session_id
        codec = sessions.codec_for_archive(archive_path)
        raw_digests = codec.member_digests(archive_path)
        wrap_prefix = detect_archive_wrapper_prefix(raw_digests.keys(), stem)
        if not wrap_prefix:
            return "noop", {}

        nonce = secrets.token_hex(6)
        stage_name = f".repack-{stem}-{nonce}"
        publish_name = f".{archive_path.name}.repack.{nonce}.tmp"
        stage_parent = admitted / stage_name
        publish_tmp = admitted / publish_name
        created_stage = False
        created_tmp = False
        replaced = False
        with _owned_dir_op(store_index, admitted):
            with publication_directory(admitted, create=False) as pub:
                pub.mkdir(stage_name, private=True)
                created_stage = True
        try:
            extract_dir = stage_parent / "extract"
            extract_dir.mkdir(mode=0o700)
            codec.extract_all(archive_path, extract_dir)
            inner_dir = extract_dir / stem
            if existing_real_directory(inner_dir) is None:
                return "error_digest_mismatch", {"reason": "missing_wrapped_root"}
            private_archive = stage_parent / f"repacked{codec.suffix}"
            codec.archive_dir(inner_dir, private_archive)
            verified_digests = codec.member_digests(private_archive)
            if verified_digests != expected_digests:
                return "error_digest_mismatch", {}

            # Stage in `store` with private creation (owner-only DACL on Windows / 0600 POSIX),
            # flush data to disk, then restore original archive permissions / Windows DACL.
            with _owned_dir_op(store_index, admitted):
                with publication_directory(admitted, create=False) as pub:
                    with pub.create(publish_name, mode=0o600) as out_fh:
                        created_tmp = True
                        with private_archive.open("rb") as in_fh:
                            shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
                        out_fh.flush()
                        os.fsync(out_fh.fileno())

            if sys.platform == "win32":
                if not _copy_windows_dacl(archive_path, publish_tmp):
                    return "skipped_permissions_not_preservable", {
                        "reason": "cannot_preserve_windows_owner_or_dacl"
                    }
            elif not _preserve_posix_access(archive_path, publish_tmp):
                return "skipped_permissions_not_preservable", {
                    "reason": "cannot_preserve_posix_owner_group_or_acl"
                }
            _flush_regular_file(publish_tmp)

            if on_before_retire is not None:
                on_before_retire("repack_wrapped_archive", archive_path)
            if (
                _archive_set_for_id(admitted, session_id, store_index=store_index) != arc_paths
                or any(_file_stamp(p) != st for p, st in before_stamps.items())
                or (capture_raw and _raw_file_hashes(arc_paths) != arc_before_hashes)
            ):
                return "skipped_source_changed", {}

            with _owned_dir_op(store_index, admitted):
                with publication_directory(admitted, create=False) as pub:
                    pub.replace(publish_name, archive_path.name)
                    created_tmp = False
                    replaced = True
            return "applied", {
                "members": len(verified_digests),
                "events_sha256": verified_digests[sessions.EVENTS_MEMBER].sha256,
            }
        finally:
            if created_tmp or created_stage:
                with _owned_dir_op(store_index, admitted):
                    if created_tmp:
                        with suppress(OSError):
                            publish_tmp.unlink()
                    if created_stage:
                        shutil.rmtree(stage_parent, ignore_errors=True)
            if replaced and store_index is not None and store_index.root == admitted:
                store_index.record_replaced_archive(session_id, archive_path)


def _retire_identical_live_overlap_apply(
    live_dir: Path,
    archived_root: Path,
    source_root: Path,
    session_id: str,
    *,
    now_ns: int,
    min_settle_ns: int,
    ignore_stale_locks: bool,
    writers_quiesced: bool,
    audit_stamps: dict[str, Any] | None = None,
    retire_name: str | None = None,
    store_index: ArchivedStoreIndex | None = None,
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    if not writers_quiesced:
        return "skipped_writers_not_quiesced", {"reason": "writers_not_quiesced"}
    if _has_active_replacement(source_root):
        return "skipped_not_settled", {"reason": "pending_replacement_recovery"}
    real_archived = existing_real_directory(archived_root)
    if real_archived is None:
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

    # Capture full archive set, stamps, and (on Windows) pre-read raw hashes
    # BEFORE member verification, verify all agree & stay stable.
    capture_raw = sys.platform == "win32"
    agree, arc_paths, arc_before_stamps, arc_digests, arc_before_hashes = (
        _snapshot_and_verify_archives(
            real_archived,
            session_id,
            capture_raw_hashes=capture_raw,
            store_index=store_index,
        )
    )
    if not agree or not arc_paths:
        return "skipped_conflict", {"reason": "archive_set_disagrees_or_unreadable"}

    # Verify every reader-preferred sidecar (including usage-evidence.json and
    # canonical evidence shards) matches the verified archive, keeping the exact
    # SHA-256 from that read.
    arc_shard_members = tuple(
        m for m in arc_digests if usage_evidence_shard_number(m) is not None
    )
    sc_paths = _sidecar_paths_for_id(
        real_archived, session_id, store_index=store_index, extra_members=arc_shard_members
    )
    sidecars_ok, sc_mismatches, sc_before_stamps, sc_before_hashes = (
        _sidecars_agree_with_archive(
            real_archived, session_id, arc_digests, sidecar_paths=sc_paths
        )
    )
    if not sidecars_ok:
        return "skipped_conflict", {
            "reason": "archive_sidecar_disagreement",
            "mismatched_sidecars": sc_mismatches,
        }

    # Apply min_settle_ns cutoff to surviving archives AND reader-preferred sidecars.
    cutoff_ns = now_ns - min_settle_ns
    if any(st[3] > cutoff_ns for st in arc_before_stamps.values()):
        return "skipped_not_settled", {"reason": "recently_modified_archive"}
    if any(st[3] > cutoff_ns for st in sc_before_stamps.values()):
        return "skipped_not_settled", {"reason": "recently_modified_sidecar"}

    # Reject any source change between audit and locked apply.
    if isinstance(audit_stamps, dict):
        if (
            ("live" in audit_stamps and _serialize_stamps(before_stamps) != audit_stamps["live"])
            or (
                "archives" in audit_stamps
                and _serialize_stamps(arc_before_stamps) != audit_stamps["archives"]
            )
            or (
                "sidecars" in audit_stamps
                and _serialize_stamps(sc_before_stamps) != audit_stamps["sidecars"]
            )
        ):
            return "skipped_source_changed", {"reason": "changed_since_audit"}

    live_digests = _hash_live_tree(live_dir, before_stamps)
    if live_digests is None:
        return "skipped_source_changed", {"reason": "live_changed_during_hash"}
    comparable_live = {
        k: v
        for k, v in live_digests.items()
        if not (ignore_stale_locks and _is_inuse_lock(k))
    }
    comparable_archive = {
        k: v
        for k, v in arc_digests.items()
        if not (ignore_stale_locks and _is_inuse_lock(k))
    }
    if sessions.EVENTS_MEMBER not in comparable_live or comparable_live != comparable_archive:
        return "skipped_conflict", {}

    # Flush surviving archive(s), verified reader-preferred sidecars, and the
    # archived directory FIRST, BEFORE the final stamp/hash check, so any
    # concurrent write while flushing is caught before retirement.
    try:
        for p in arc_paths:
            _flush_regular_file(p)
        for sc_p in sorted(sc_before_stamps, key=str):
            _flush_regular_file(sc_p)
        _sync_directory_durable(real_archived)
    except OSError as exc:
        return "error_durability_flush", {"error": str(exc)}

    if on_before_retire is not None:
        on_before_retire("retire_identical_live_overlap", live_dir)

    after_stamps, after_unsafe, _ = _snapshot_tree(live_dir)
    current_arcs = _archive_set_for_id(
        real_archived, session_id, store_index=store_index
    )
    current_sc_paths = _sidecar_paths_for_id(
        real_archived, session_id, store_index=store_index, extra_members=arc_shard_members
    )
    arcs_unchanged = current_arcs == arc_paths and all(
        _file_stamp(p) == st for p, st in arc_before_stamps.items()
    )
    sidecars_unchanged = set(current_sc_paths.values()) == set(sc_before_stamps) and all(
        _file_stamp(p) == st for p, st in sc_before_stamps.items()
    )
    if (
        after_unsafe
        or after_stamps != before_stamps
        or not arcs_unchanged
        or not sidecars_unchanged
    ):
        return "skipped_source_changed", {}

    # On Windows, st_ctime_ns is creation time rather than POSIX change time,
    # so re-verify live, archive, and sidecar content hashes immediately before
    # rename to catch any in-place same-size, restored-mtime rewrite.
    if capture_raw:
        if (
            _hash_live_tree(live_dir, after_stamps) != live_digests
            or _raw_file_hashes(arc_paths) != arc_before_hashes
            or _raw_file_hashes(list(sc_before_stamps)) != sc_before_hashes
        ):
            return "skipped_source_changed", {"reason": "content_changed_in_place"}

    # Atomically rename live_dir out of session-state/ into the pre-journaled
    # exclusive private per-operation retirement directory within the
    # ordinary_publication boundary before removing it.
    effective_retire_name = retire_name or f".corpus-retire-{secrets.token_hex(8)}"
    with ordinary_publication(source_root, effective_retire_name) as retire_root:
        if retire_root is None:
            return "skipped_worktree_state_protected", {
                "reason": "retirement staging overlaps retained worktree-state collection"
            }
        retire_dir = retire_root / effective_retire_name
        with publication_directory(retire_root, create=False) as pub:
            pub.mkdir(effective_retire_name, private=True)
        try:
            moved_target = retire_dir / session_id
            os.rename(live_dir, moved_target)
            _sync_directory_durable(live_dir.parent)
            _remove_retired_tree(moved_target)
        finally:
            with publication_directory(retire_root, create=False) as pub:
                with suppress(OSError):
                    pub.rmdir(effective_retire_name)
    return "applied", {
        "verified_archives": [p.name for p in arc_paths],
        "verified_sidecars": [p.name for p in sorted(sc_before_stamps, key=str)],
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
    on_after_audit: Callable[[dict[str, Any]], None] | None = None,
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
            include_stamps=True,
        )
        if on_after_audit is not None:
            on_after_audit(audit)

        operations: list[dict[str, Any]] = []
        outcome_counts: Counter[str] = Counter()
        # Carry forward stamps ONLY for exact file paths this run verified and
        # modified, scoped by (archived_dir, session_id) so repairs in one
        # source never pollute another source carrying the same session ID.
        self_archive_stamps: dict[str, list[int]] = {}
        self_sidecar_stamps: dict[tuple[str, str], dict[str, list[int]]] = {}
        store_indexes: dict[Path, ArchivedStoreIndex] = {}

        def _index_for(archived_dir: Path) -> ArchivedStoreIndex | None:
            real_dir = existing_real_directory(archived_dir)
            if real_dir is None:
                return None
            idx = store_indexes.get(real_dir)
            if idx is None:
                idx = ArchivedStoreIndex(real_dir)
                store_indexes[real_dir] = idx
            return idx

        for finding in audit["findings"]:
            action = finding.get("action")
            if not action or action not in selected_actions:
                continue
            source_key = str(finding["source_key"])
            session_id = finding.get("session_id")
            target = Path(finding["path"])
            source_archived_dir = str(
                resolved.joinpath(*source_key.split("/")) / "archived"
            )
            raw_audit_stamps = finding.get("audit_stamps")
            audit_stamps: dict[str, Any] | None = None
            if isinstance(raw_audit_stamps, dict):
                audit_stamps = {
                    k: dict(v) if isinstance(v, dict) else v for k, v in raw_audit_stamps.items()
                }
                if isinstance(audit_stamps.get("archives"), dict):
                    for apath in list(audit_stamps["archives"]):
                        if apath in self_archive_stamps:
                            audit_stamps["archives"][apath] = self_archive_stamps[apath]
                if isinstance(audit_stamps.get("sidecars"), dict) and session_id:
                    own_sidecars = self_sidecar_stamps.get(
                        (source_archived_dir, str(session_id)), {}
                    )
                    for spath, sst in own_sidecars.items():
                        audit_stamps["sidecars"][spath] = sst

            if not apply:
                if finding.get("settled", True):
                    if (
                        action in ("extract_missing_sidecars", "repack_wrapped_archive")
                        and not platform_supports_acl_preservation()
                    ):
                        outcome = "would_skip_platform_unsupported"
                    else:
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
            op_id = secrets.token_hex(8)
            retire_name: str | None = None
            intent_record: dict[str, Any] = {
                "operation_id": op_id,
                "phase": "intent",
                "timestamp": _utcnow_iso(),
                "action": action,
                "source_key": source_key,
                "session_id": session_id,
                "path": str(target),
            }
            if action == "retire_identical_live_overlap" and session_id:
                retire_name = f".corpus-retire-{secrets.token_hex(8)}"
                retire_dir_path = resolved.joinpath(*source_key.split("/")) / retire_name
                intent_record["retire_dir"] = str(retire_dir_path)
                intent_record["retire_target"] = str(retire_dir_path / str(session_id))
            journal.write(intent_record)

            try:
                source_root = _source_root_for_target(resolved, source_key)
                lock_file = source_root / _SOURCE_RESCUE_LOCK
                with sync_lock(lock_file, timeout=5, wait=False) as acquired:
                    if not acquired:
                        outcome, details = "skipped_writer_busy", {"lock": str(lock_file)}
                    elif action == "extract_missing_sidecars":
                        outcome, details = _extract_missing_sidecars_apply(
                            target,
                            source_root,
                            str(session_id),
                            now_ns=now_ns,
                            min_settle_ns=min_settle_ns,
                            writers_quiesced=writers_quiesced,
                            audit_stamps=audit_stamps,
                            store_index=_index_for(target.parent),
                        )
                        if outcome == "applied":
                            bucket = self_sidecar_stamps.setdefault(
                                (str(target.parent), str(session_id)), {}
                            )
                            for m in details.get("written_sidecars") or []:
                                sc_p = target.parent / f"{session_id}.{m}"
                                sc_st = _file_stamp(sc_p)
                                if sc_st is not None:
                                    bucket[str(sc_p)] = list(sc_st)
                    elif action == "repack_wrapped_archive":
                        outcome, details = _repack_wrapped_archive_apply(
                            target,
                            source_root,
                            str(session_id),
                            now_ns=now_ns,
                            min_settle_ns=min_settle_ns,
                            writers_quiesced=writers_quiesced,
                            audit_stamps=audit_stamps,
                            store_index=_index_for(target.parent),
                            on_before_retire=on_before_retire,
                        )
                        if outcome == "applied":
                            new_st = _file_stamp(target)
                            if new_st is not None:
                                self_archive_stamps[str(target)] = list(new_st)
                    elif action == "retire_identical_live_overlap":
                        archived_dir = source_root / "archived"
                        outcome, details = _retire_identical_live_overlap_apply(
                            target,
                            archived_dir,
                            source_root,
                            str(session_id),
                            now_ns=now_ns,
                            min_settle_ns=min_settle_ns,
                            ignore_stale_locks=ignore_stale_locks,
                            writers_quiesced=writers_quiesced,
                            audit_stamps=audit_stamps,
                            retire_name=retire_name,
                            store_index=_index_for(archived_dir),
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
                "operation_id": op_id,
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
