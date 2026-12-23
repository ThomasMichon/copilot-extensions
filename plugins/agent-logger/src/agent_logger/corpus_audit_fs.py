"""Read-only filesystem snapshot, settle, and bounded comparison helpers for corpus audit."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from agent_logger import sessions
from agent_logger.session_codecs import ArchiveMemberDigest
from agent_logger.source_roots import SourceLayoutError
from agent_logger.sync.provenance import existing_real_directory, is_link_or_reparse

_MAX_TREE_FILES = 20_000

#: ``(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)`` file stamp.
FileStamp = tuple[int, int, int, int, int]


def file_stamp(path: Path) -> FileStamp | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if is_link_or_reparse(path, info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def hash_regular_file(
    path: Path, *, expected_size: int | None = None
) -> ArchiveMemberDigest | None:
    """Hash regular *path*; if *expected_size* is given, stop early if size diverges."""
    info = path.lstat()
    if is_link_or_reparse(path, info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise SourceLayoutError(f"expected regular file: {path}")
    if expected_size is not None and info.st_size != expected_size:
        return None
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as fh:
        while True:
            chunk_limit = (
                min(1024 * 1024, expected_size - size + 1)
                if expected_size is not None
                else 1024 * 1024
            )
            chunk = fh.read(chunk_limit)
            if not chunk:
                break
            size += len(chunk)
            if expected_size is not None and size > expected_size:
                return None
            hasher.update(chunk)
    if expected_size is not None and size != expected_size:
        return None
    return ArchiveMemberDigest(size=size, sha256=hasher.hexdigest())


def is_inuse_lock(rel_posix: str) -> bool:
    return (
        "/" not in rel_posix
        and rel_posix.startswith("inuse.")
        and rel_posix.endswith(".lock")
    )


def optional_real_store(path: Path) -> Path | None:
    """Return real non-link directory *path*, ``None`` if absent, else raise."""
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    real = existing_real_directory(path)
    if real is None:
        raise SourceLayoutError(f"unsafe or linked store directory: {path}")
    return real


def snapshot_tree(root: Path) -> tuple[dict[str, FileStamp], bool, list[str]]:
    """Return ``(files_by_rel_posix, has_unsafe_link_or_limit, lock_files)`` for *root*.

    Counts every directory entry incrementally as ``os.scandir`` yields it
    (including empty directories) so neither empty-directory trees nor huge
    single directories can exhaust memory before the budget stops traversal.
    """
    stamps: dict[str, FileStamp] = {}
    lock_files: list[str] = []
    has_unsafe = False
    entries_seen = 0

    if existing_real_directory(root) is None:
        return {}, True, []

    pending: list[tuple[Path, str]] = [(root, "")]
    while pending:
        cur_dir, prefix = pending.pop()
        batch: list[tuple[str, Path, os.stat_result]] = []
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    entries_seen += 1
                    if entries_seen > _MAX_TREE_FILES:
                        return stamps, True, sorted(lock_files)
                    child = cur_dir / entry.name
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        has_unsafe = True
                        continue
                    batch.append((entry.name, child, info))
        except OSError:
            return stamps, True, sorted(lock_files)
        batch.sort(key=lambda item: item[0])
        for ename, child, info in batch:
            rel = f"{prefix}/{ename}" if prefix else ename
            if is_link_or_reparse(child, info.st_mode):
                has_unsafe = True
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append((child, rel))
            elif stat.S_ISREG(info.st_mode):
                stamps[rel] = (
                    info.st_dev,
                    info.st_ino,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )
                if is_inuse_lock(rel):
                    lock_files.append(rel)
            else:
                has_unsafe = True
    return stamps, has_unsafe, sorted(lock_files)


def tree_is_settled(
    stamps: dict[str, FileStamp],
    lock_files: list[str],
    *,
    now_ns: int,
    min_settle_ns: int,
    ignore_stale_locks: bool = False,
) -> tuple[bool, str | None]:
    if lock_files and not ignore_stale_locks:
        return False, "active_lock_present"
    cutoff_ns = now_ns - min_settle_ns
    for rel, (_, _, _, mtime_ns, _) in stamps.items():
        if mtime_ns > cutoff_ns:
            return False, f"recently_modified:{rel}"
    return True, None


def compare_live_to_archive(
    live_dir: Path,
    stamps: dict[str, FileStamp],
    arc_digests: dict[str, ArchiveMemberDigest],
    *,
    ignore_stale_locks: bool,
) -> tuple[list[str], list[str], list[str], int]:
    """Compare live tree against *arc_digests*, hashing only size-matching files."""
    comparable_live = {
        k: v
        for k, v in stamps.items()
        if not (ignore_stale_locks and is_inuse_lock(k))
    }
    comparable_archive = {
        k: v
        for k, v in arc_digests.items()
        if not (ignore_stale_locks and is_inuse_lock(k))
    }
    extra_in_live = sorted(k for k in comparable_live if k not in comparable_archive)
    extra_in_archive = sorted(k for k in comparable_archive if k not in comparable_live)
    mismatched: list[str] = []
    size_matched: list[str] = []
    for rel in sorted(comparable_live):
        arc_dig = comparable_archive.get(rel)
        if arc_dig is None:
            continue
        if comparable_live[rel][2] != arc_dig.size:
            mismatched.append(rel)
        else:
            size_matched.append(rel)

    if not extra_in_live and not extra_in_archive and not mismatched:
        for rel in size_matched:
            arc_dig = comparable_archive[rel]
            live_path = live_dir / Path(*rel.split("/"))
            try:
                live_dig = hash_regular_file(live_path, expected_size=arc_dig.size)
            except (OSError, SourceLayoutError):
                live_dig = None
            if live_dig != arc_dig:
                mismatched.append(rel)

    return extra_in_live, extra_in_archive, mismatched, len(comparable_live)


_READER_PREFERRED_SIDECARS: tuple[str, ...] = (
    *sessions.SIDECAR_MEMBERS,
    "usage-evidence.json",
)


def sidecars_agree_with_archive(
    archived_root: Path,
    session_id: str,
    archive_digests: dict[str, ArchiveMemberDigest],
    *,
    sidecar_paths: dict[str, Path] | None = None,
) -> tuple[bool, list[str], dict[Path, FileStamp]]:
    """Verify every existing reader-preferred archive sidecar matches the archive bytes.

    Includes ``usage-evidence.json`` alongside ``sessions.SIDECAR_MEMBERS``
    because analytics prefers adjacent ``<id>.usage-evidence.json`` over an
    embedded archive member. Checks archive-member presence and exact byte size
    before reading so stale oversized sidecars are never hashed to EOF.
    """
    mismatches: list[str] = []
    sidecar_stamps: dict[Path, FileStamp] = {}
    for member in _READER_PREFERRED_SIDECARS:
        sc_path = (
            sidecar_paths[member]
            if sidecar_paths is not None and member in sidecar_paths
            else archived_root / f"{session_id}.{member}"
        )
        try:
            sc_path.lstat()
        except FileNotFoundError:
            continue
        st = file_stamp(sc_path)
        if st is None:
            mismatches.append(member)
            continue
        sidecar_stamps[sc_path] = st
        expected = archive_digests.get(member)
        if expected is None or st[2] != expected.size:
            mismatches.append(member)
            continue
        try:
            sc_digest = hash_regular_file(sc_path, expected_size=expected.size)
        except (OSError, SourceLayoutError):
            mismatches.append(member)
            continue
        if sc_digest != expected:
            mismatches.append(member)
    return not mismatches, mismatches, sidecar_stamps
