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

import ctypes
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
from contextlib import ExitStack, suppress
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
    _serialize_stamps,
    _sidecars_agree_with_archive,
    _snapshot_and_verify_archives,
    _snapshot_tree,
    _tree_is_settled,
    _utcnow_iso,
    platform_supports_acl_preservation,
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
    is_link_or_reparse,
    windows_extended_path,
)
from agent_logger.sync.publication_directory import publication_directory
from agent_logger.sync.worktree_state_namespace import ordinary_publication
from agent_logger.sync.worktree_state_preservation import (
    WorktreeStatePreservationError,
    require_disposable_tree,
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


def _sync_directory_durable(directory: Path) -> None:
    """Enforce a native directory durability barrier on both POSIX and Windows."""
    with publication_directory(directory, create=False) as pub:
        pub.sync()


def _flush_regular_file(path: Path) -> None:
    """Flush a regular file's buffers to storage without following links."""
    if sys.platform == "win32":
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.FlushFileBuffers.argtypes = [wintypes.HANDLE]
        kernel.FlushFileBuffers.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.CreateFileW(
            windows_extended_path(path),
            0x40000000,  # GENERIC_WRITE
            0x00000007,  # FILE_SHARE_READ | WRITE | DELETE
            None,
            3,  # OPEN_EXISTING
            0x00000080,  # FILE_ATTRIBUTE_NORMAL
            None,
        )
        if handle in (None, wintypes.HANDLE(-1).value):
            raise ctypes.WinError()
        try:
            if not kernel.FlushFileBuffers(handle):
                raise ctypes.WinError()
        finally:
            if not kernel.CloseHandle(handle):
                raise ctypes.WinError()
        return

    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _copy_windows_dacl(source: Path, dest: Path) -> None:
    """Copy the original archive's Windows DACL (and protection flag) onto *dest*.

    Raises OSError if the security descriptor cannot be read or applied so
    callers fail closed and leave the original archive untouched.
    """
    if sys.platform != "win32":
        return
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p

    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    # SE_FILE_OBJECT = 1, DACL_SECURITY_INFORMATION = 0x00000004
    err = advapi.GetNamedSecurityInfoW(
        windows_extended_path(source),
        1,
        0x00000004,
        None,
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(descriptor),
    )
    if err:
        raise ctypes.WinError(err)
    try:
        control = wintypes.WORD()
        revision = wintypes.DWORD()
        if not advapi.GetSecurityDescriptorControl(
            descriptor, ctypes.byref(control), ctypes.byref(revision)
        ):
            raise ctypes.WinError()
        # SE_DACL_PROTECTED = 0x1000
        sec_info = 0x00000004 | (0x80000000 if (control.value & 0x1000) else 0x20000000)
        set_err = advapi.SetNamedSecurityInfoW(
            windows_extended_path(dest), 1, sec_info, None, None, dacl, None
        )
        if set_err:
            raise ctypes.WinError(set_err)
    finally:
        kernel.LocalFree(descriptor)


def _validate_journal_location(journal_path: Path, corpus_root: Path) -> None:
    """Reject journal paths pointing into managed stores, corpus files, or symlinks."""
    if any(p.casefold() in _FORBIDDEN_JOURNAL_COMPONENTS for p in journal_path.parts):
        raise ValueError(
            f"normalization journal must live outside managed session stores: {journal_path}"
        )
    low_name = journal_path.name.casefold()
    if low_name in _FORBIDDEN_JOURNAL_NAMES or any(
        low_name.endswith(suf) for suf in _FORBIDDEN_JOURNAL_SUFFIXES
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
    """Refuse to append to an existing file that is not a newline-terminated journal."""
    raw_bytes = path.read_bytes()
    if not raw_bytes:
        return
    if not raw_bytes.endswith(b"\n"):
        raise ValueError(f"existing normalization journal lacks trailing newline: {path}")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"existing file is not a UTF-8 normalization journal: {path}") from exc
    for line_no, raw in enumerate(text.splitlines(), 1):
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


def _publish_bytes_exclusive(store: Path, filename: str, data: bytes) -> bool:
    """Atomically publish *filename* inside *store* privately and only if absent."""
    tmp_name = f".{filename}.{secrets.token_hex(6)}.tmp"
    with publication_directory(store, create=False) as pub:
        created = False
        try:
            with pub.create(tmp_name, mode=0o600) as fh:
                created = True
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.link(store / tmp_name, store / filename)
            except FileExistsError:
                return False
            pub.sync()
            return True
        finally:
            if created:
                pub.unlink(tmp_name)


def _source_root_for_target(corpus_root: Path, source_key: str) -> Path:
    parts = source_key.split("/")
    candidate = corpus_root.joinpath(*parts)
    real = existing_real_directory(candidate)
    if real is None:
        raise OSError(f"source root is missing or unsafe: {candidate}")
    return real


def _has_posix_acl(path: Path) -> bool | None:
    """Return ``True`` if *path* has a POSIX ACL xattr, ``False`` if none, ``None`` if unknown."""
    listxattr = getattr(os, "listxattr", None)
    if not callable(listxattr):
        return None
    try:
        xattrs = listxattr(path, follow_symlinks=False)
    except OSError:
        return None
    return any(
        x in ("system.posix_acl_access", "system.posix_acl_default")
        or x.startswith("system.posix_acl_")
        for x in xattrs
    )


def _preserve_posix_access(source: Path, dest: Path) -> bool:
    """Preserve POSIX mode/owner/group and fail closed if source OR dest has/may have ACLs."""
    if sys.platform == "win32":
        return True
    # Fail closed if ACLs exist or cannot be inspected on EITHER source OR staged dest
    # (dest may inherit a default ACL from archived/ that chmod could widen).
    for target in (source, dest):
        has_acl = _has_posix_acl(target)
        if has_acl is None or has_acl is True:
            return False
    orig_stat = source.lstat()
    dest_stat = dest.lstat()
    if orig_stat.st_uid != dest_stat.st_uid or orig_stat.st_gid != dest_stat.st_gid:
        try:
            os.chown(dest, orig_stat.st_uid, orig_stat.st_gid)
        except OSError:
            return False
    os.chmod(dest, stat.S_IMODE(orig_stat.st_mode) & 0o777)
    return True


def _extract_missing_sidecars_apply(
    archive_path: Path,
    session_id: str,
    *,
    writers_quiesced: bool,
    audit_stamps: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    if not writers_quiesced:
        return "skipped_writers_not_quiesced", {"reason": "writers_not_quiesced"}
    store = existing_real_directory(archive_path.parent)
    if store is None:
        return "skipped_unsafe", {}

    with ordinary_publication(store, archive_path.name) as admitted:
        if admitted is None:
            return "skipped_worktree_state_protected", {
                "reason": "store overlaps retained worktree-state collection"
            }

        agree, arc_paths, before_stamps, _ = _snapshot_and_verify_archives(admitted, session_id)
        if not agree or archive_path not in arc_paths:
            return "skipped_conflict", {"reason": "archive_set_disagrees_or_unreadable"}
        if (
            isinstance(audit_stamps, dict)
            and "archives" in audit_stamps
            and _serialize_stamps(before_stamps) != audit_stamps["archives"]
        ):
            return "skipped_source_changed", {"reason": "changed_since_audit"}

        codec = sessions.codec_for_archive(archive_path)
        wanted = {
            m for m in EXTRACTABLE_SIDECARS if _file_stamp(admitted / f"{session_id}.{m}") is None
        }
        if not wanted:
            return "noop", {"written_sidecars": []}

        staged: dict[str, bytes] = {}
        for member in sorted(wanted):
            data = codec.read_member_bounded(archive_path, member, max_bytes=_MAX_SIDECAR_BYTES)
            if data is not None:
                staged[member] = data

        if _archive_set_for_id(admitted, session_id) != arc_paths or any(
            _file_stamp(p) != st for p, st in before_stamps.items()
        ):
            return "skipped_source_changed", {}

        written: list[str] = []
        skipped_existing: list[str] = []
        for member, data in staged.items():
            if _publish_bytes_exclusive(admitted, f"{session_id}.{member}", data):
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
    writers_quiesced: bool,
    audit_stamps: dict[str, Any] | None = None,
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    if not platform_supports_acl_preservation():
        return "skipped_permissions_not_preservable", {
            "reason": "platform_acl_preservation_unsupported"
        }
    if not writers_quiesced:
        return "skipped_writers_not_quiesced", {"reason": "writers_not_quiesced"}
    store = existing_real_directory(archive_path.parent)
    if store is None:
        return "skipped_unsafe", {}

    with ordinary_publication(store, archive_path.name) as admitted:
        if admitted is None:
            return "skipped_worktree_state_protected", {
                "reason": "store overlaps retained worktree-state collection"
            }

        # Capture and compare ALL same-ID archives (wrapper-normalized) before repacking.
        agree, arc_paths, before_stamps, expected_digests = _snapshot_and_verify_archives(
            admitted, session_id, allow_wrapped=True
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

        codec = sessions.codec_for_archive(archive_path)
        raw_digests = codec.member_digests(archive_path)
        wrap_prefix = detect_archive_wrapper_prefix(raw_digests.keys(), session_id)
        if not wrap_prefix:
            return "noop", {}

        nonce = secrets.token_hex(6)
        stage_name = f".repack-{session_id}-{nonce}"
        publish_name = f".{archive_path.name}.repack.{nonce}.tmp"
        stage_parent = admitted / stage_name
        publish_tmp = admitted / publish_name
        created_stage = False
        created_tmp = False
        with publication_directory(admitted, create=False) as pub:
            pub.mkdir(stage_name, private=True)
            created_stage = True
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

            # Stage in `store` with private creation (owner-only DACL on Windows / 0600 POSIX),
            # flush data to disk, then restore original archive permissions / Windows DACL.
            with publication_directory(admitted, create=False) as pub:
                with pub.create(publish_name, mode=0o600) as out_fh:
                    created_tmp = True
                    with private_archive.open("rb") as in_fh:
                        shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
                    out_fh.flush()
                    os.fsync(out_fh.fileno())

            if sys.platform == "win32":
                _copy_windows_dacl(archive_path, publish_tmp)
            elif not _preserve_posix_access(archive_path, publish_tmp):
                return "skipped_permissions_not_preservable", {
                    "reason": "cannot_preserve_posix_owner_group_or_acl"
                }
            _flush_regular_file(publish_tmp)

            if on_before_retire is not None:
                on_before_retire("repack_wrapped_archive", archive_path)
            if _archive_set_for_id(admitted, session_id) != arc_paths or any(
                _file_stamp(p) != st for p, st in before_stamps.items()
            ):
                return "skipped_source_changed", {}

            with publication_directory(admitted, create=False) as pub:
                pub.replace(publish_name, archive_path.name)
                created_tmp = False
            return "applied", {
                "members": len(verified_digests),
                "events_sha256": verified_digests[sessions.EVENTS_MEMBER].sha256,
            }
        finally:
            if created_tmp:
                with suppress(OSError):
                    publish_tmp.unlink()
            if created_stage:
                shutil.rmtree(stage_parent, ignore_errors=True)


def _remove_retired_tree(tree: Path) -> None:
    """Remove an already-renamed retirement tree, clearing read-only bits if needed."""

    def _handle_readonly(func: Any, path_str: str, _exc: Any) -> None:
        with suppress(OSError):
            os.chmod(path_str, stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
        func(path_str)

    shutil.rmtree(tree, onerror=_handle_readonly)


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
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    if not writers_quiesced:
        return "skipped_writers_not_quiesced", {"reason": "writers_not_quiesced"}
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

    # Capture full archive set + stamps BEFORE hashing, verify all agree & stay stable.
    agree, arc_paths, arc_before_stamps, arc_digests = _snapshot_and_verify_archives(
        real_archived, session_id
    )
    if not agree or not arc_paths:
        return "skipped_conflict", {"reason": "archive_set_disagrees_or_unreadable"}

    # Verify adjacent sidecars preferred by sessions.read_member also match.
    sidecars_ok, sc_mismatches, sc_before_stamps = _sidecars_agree_with_archive(
        real_archived, session_id, arc_digests
    )
    if not sidecars_ok:
        return "skipped_conflict", {
            "reason": "archive_sidecar_disagreement",
            "mismatched_sidecars": sc_mismatches,
        }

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

    # Flush surviving archive(s) and parent directory FIRST, BEFORE the final
    # stamp check, so any append/rotation while flushing is caught before deletion.
    try:
        for p in arc_paths:
            _flush_regular_file(p)
        _sync_directory_durable(real_archived)
    except OSError as exc:
        return "error_durability_flush", {"error": str(exc)}

    if on_before_retire is not None:
        on_before_retire("retire_identical_live_overlap", live_dir)

    after_stamps, after_unsafe, _ = _snapshot_tree(live_dir)
    current_arcs = _archive_set_for_id(real_archived, session_id)
    arcs_unchanged = current_arcs == arc_paths and all(
        _file_stamp(p) == st for p, st in arc_before_stamps.items()
    )
    sidecars_unchanged = all(
        _file_stamp(p) == st for p, st in sc_before_stamps.items()
    ) and all(
        _file_stamp(real_archived / f"{session_id}.{m}") is None
        for m in sessions.SIDECAR_MEMBERS
        if (real_archived / f"{session_id}.{m}") not in sc_before_stamps
    )
    if (
        after_unsafe
        or after_stamps != before_stamps
        or not arcs_unchanged
        or not sidecars_unchanged
    ):
        return "skipped_source_changed", {}

    # On Windows, st_ctime_ns is creation time rather than POSIX change time,
    # so re-verify live content digests immediately before rename to catch any
    # in-place same-size, restored-mtime rewrite.
    if sys.platform == "win32":
        final_digests = _hash_live_tree(live_dir, after_stamps)
        if final_digests != live_digests:
            return "skipped_source_changed", {"reason": "content_changed_in_place"}

    # Atomically rename live_dir out of session-state/ into an exclusive private
    # per-operation retirement directory within the ordinary_publication boundary
    # before removing it (never reusing an unverified pre-existing directory).
    retire_name = f".corpus-retire-{secrets.token_hex(8)}"
    with ordinary_publication(source_root, retire_name) as retire_root:
        if retire_root is None:
            return "skipped_worktree_state_protected", {
                "reason": "retirement staging overlaps retained worktree-state collection"
            }
        retire_dir = retire_root / retire_name
        with publication_directory(retire_root, create=False) as pub:
            pub.mkdir(retire_name, private=True)
        try:
            moved_target = retire_dir / session_id
            os.rename(live_dir, moved_target)
            _sync_directory_durable(live_dir.parent)
            _remove_retired_tree(moved_target)
        finally:
            with publication_directory(retire_root, create=False) as pub:
                with suppress(OSError):
                    pub.rmdir(retire_name)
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
        )
        if on_after_audit is not None:
            on_after_audit(audit)

        operations: list[dict[str, Any]] = []
        outcome_counts: Counter[str] = Counter()

        for finding in audit["findings"]:
            action = finding.get("action")
            if not action or action not in selected_actions:
                continue
            source_key = str(finding["source_key"])
            session_id = finding.get("session_id")
            target = Path(finding["path"])
            audit_stamps = finding.get("audit_stamps")

            if not apply:
                if finding.get("settled", True):
                    outcome = "planned"
                elif finding.get("settle_reason") == "platform_acl_preservation_unsupported":
                    outcome = "would_skip_platform_unsupported"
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
                        outcome, details = _extract_missing_sidecars_apply(
                            target,
                            str(session_id),
                            writers_quiesced=writers_quiesced,
                            audit_stamps=audit_stamps,
                        )
                    elif action == "repack_wrapped_archive":
                        outcome, details = _repack_wrapped_archive_apply(
                            target,
                            str(session_id),
                            now_ns=now_ns,
                            min_settle_ns=min_settle_ns,
                            writers_quiesced=writers_quiesced,
                            audit_stamps=audit_stamps,
                            on_before_retire=on_before_retire,
                        )
                    elif action == "retire_identical_live_overlap":
                        outcome, details = _retire_identical_live_overlap_apply(
                            target,
                            source_root / "archived",
                            source_root,
                            str(session_id),
                            now_ns=now_ns,
                            min_settle_ns=min_settle_ns,
                            ignore_stale_locks=ignore_stale_locks,
                            writers_quiesced=writers_quiesced,
                            audit_stamps=audit_stamps,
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
