"""Read-only filesystem snapshot, settle, and bounded comparison helpers for corpus audit."""

from __future__ import annotations

import hashlib
import os
import stat
import tarfile
import zipfile
import zlib
from pathlib import Path

from agent_logger import sessions
from agent_logger.analytics_archive_io import store_is_case_insensitive
from agent_logger.analytics_io import detect_archive_wrapper_prefix
from agent_logger.session_codecs import ArchiveMemberDigest
from agent_logger.source_roots import SourceLayoutError
from agent_logger.sync.provenance import existing_real_directory, is_link_or_reparse

_MAX_TREE_FILES = 20_000
_MAX_ABANDONED_CHILDREN = 20

#: ``(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)`` file stamp.
FileStamp = tuple[int, int, int, int, int]

#: Reader-preferred archive sidecars that must agree with the archive bytes
#: before a live session overlap may be retired.
READER_PREFERRED_SIDECARS: tuple[str, ...] = (
    *sessions.SIDECAR_MEMBERS,
    "usage-evidence.json",
)


def serialize_stamps(
    stamps: dict[str, FileStamp] | dict[Path, FileStamp],
) -> dict[str, list[int]]:
    """Serialize file stamps into deterministic JSON-compatible lists."""
    return {str(k): list(v) for k, v in sorted(stamps.items(), key=lambda item: str(item[0]))}


def parse_sidecar_filename(
    name: str, *, case_insensitive: bool = False
) -> tuple[str, str] | None:
    """Return ``(session_id, member_name)`` if *name* is a recognized archive sidecar."""
    folded = name.casefold() if case_insensitive else name
    for member in READER_PREFERRED_SIDECARS:
        suffix = f".{member}"
        target = suffix.casefold() if case_insensitive else suffix
        if folded.endswith(target) and len(name) > len(suffix):
            return name[: -len(suffix)], member
    return None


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


def sidecars_agree_with_archive_hashed(
    archived_root: Path,
    session_id: str,
    archive_digests: dict[str, ArchiveMemberDigest],
    *,
    sidecar_paths: dict[str, Path] | None = None,
) -> tuple[bool, list[str], dict[Path, FileStamp], dict[str, str]]:
    """Verify every existing reader-preferred archive sidecar matches the archive bytes.

    Includes ``usage-evidence.json`` alongside ``sessions.SIDECAR_MEMBERS``
    because analytics prefers adjacent ``<id>.usage-evidence.json`` over an
    embedded archive member. Checks archive-member presence and exact byte size
    before reading so stale oversized sidecars are never hashed to EOF, and
    returns ``(ok, mismatches, sidecar_stamps, verified_sha256_by_path)`` so
    callers keep the exact raw hash from the verified read without a second
    TOCTOU window.
    """
    mismatches: list[str] = []
    sidecar_stamps: dict[Path, FileStamp] = {}
    sidecar_hashes: dict[str, str] = {}
    for member in READER_PREFERRED_SIDECARS:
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
        if sc_digest != expected or file_stamp(sc_path) != st:
            mismatches.append(member)
            continue
        sidecar_hashes[str(sc_path)] = sc_digest.sha256
    return not mismatches, mismatches, sidecar_stamps, sidecar_hashes


def sidecars_agree_with_archive(
    archived_root: Path,
    session_id: str,
    archive_digests: dict[str, ArchiveMemberDigest],
    *,
    sidecar_paths: dict[str, Path] | None = None,
) -> tuple[bool, list[str], dict[Path, FileStamp]]:
    """Verify every existing reader-preferred archive sidecar matches the archive bytes."""
    ok, mismatches, sidecar_stamps, _ = sidecars_agree_with_archive_hashed(
        archived_root, session_id, archive_digests, sidecar_paths=sidecar_paths
    )
    return ok, mismatches, sidecar_stamps


def raw_file_hashes(paths: list[Path]) -> dict[str, str]:
    """Return ``{str(path): sha256}`` for regular files, raising on links or missing files."""
    out: dict[str, str] = {}
    for p in sorted(paths, key=str):
        digest = hash_regular_file(p)
        if digest is None:
            raise SourceLayoutError(f"failed to hash regular file: {p}")
        out[str(p)] = digest.sha256
    return out


def archive_set_for_id(archived_root: Path, session_id: str) -> list[Path]:
    """Return sorted archive paths belonging to *session_id* in *archived_root*."""
    ci = store_is_case_insensitive(archived_root)
    target_key = session_id.casefold() if ci else session_id
    matches: list[Path] = []
    for entry in sorted(archived_root.iterdir(), key=lambda p: p.name):
        info = entry.lstat()
        if is_link_or_reparse(entry, info.st_mode):
            raise SourceLayoutError(f"linked entry in archived store: {entry}")
        stem = sessions.archive_stem(entry)
        if stem is None:
            continue
        if (stem.casefold() if ci else stem) != target_key:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise SourceLayoutError(f"session observation is not regular: {entry}")
        matches.append(entry)
    return matches


def sidecar_paths_for_id(archived_root: Path, session_id: str) -> dict[str, Path]:
    """Return ``{member_name: path}`` for all recognized sidecars of *session_id*."""
    ci = store_is_case_insensitive(archived_root)
    target_key = session_id.casefold() if ci else session_id
    matches: dict[str, Path] = {}
    for entry in sorted(archived_root.iterdir(), key=lambda p: p.name):
        info = entry.lstat()
        if is_link_or_reparse(entry, info.st_mode):
            raise SourceLayoutError(f"linked entry in archived store: {entry}")
        if sessions.archive_stem(entry) is not None:
            continue
        parsed = parse_sidecar_filename(entry.name, case_insensitive=ci)
        if parsed is None:
            continue
        sid, member = parsed
        if (sid.casefold() if ci else sid) != target_key:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise SourceLayoutError(f"session sidecar is not regular: {entry}")
        matches[member] = entry
    return matches


def snapshot_and_verify_archives(
    archived_root: Path,
    session_id: str,
    *,
    allow_wrapped: bool = False,
    capture_raw_hashes: bool = False,
) -> tuple[
    bool,
    list[Path],
    dict[Path, FileStamp],
    dict[str, ArchiveMemberDigest],
    dict[str, str],
]:
    """Capture archive set, stamps, and optional pre-read raw hashes, then verify agreement.

    When *capture_raw_hashes* is ``True`` (used on Windows, where ``st_ctime_ns``
    is creation time rather than POSIX change time), raw file SHA-256 digests are
    captured *before* member verification and re-checked afterward so an in-place
    same-size, restored-mtime rewrite between verification and hash capture
    cannot slip past the caller.
    """
    arc_paths = archive_set_for_id(archived_root, session_id)
    if not arc_paths:
        return False, [], {}, {}, {}

    before_stamps: dict[Path, FileStamp] = {}
    for p in arc_paths:
        st = file_stamp(p)
        if st is None:
            return False, arc_paths, {}, {}, {}
        before_stamps[p] = st

    before_raw_hashes: dict[str, str] = {}
    if capture_raw_hashes:
        try:
            before_raw_hashes = raw_file_hashes(arc_paths)
        except (OSError, SourceLayoutError):
            return False, arc_paths, before_stamps, {}, {}

    first_digests: dict[str, ArchiveMemberDigest] | None = None
    for p in arc_paths:
        stem = sessions.archive_stem(p)
        if stem is None:
            return False, arc_paths, before_stamps, {}, before_raw_hashes
        try:
            sessions._validate_session_id(stem)
            codec = sessions.codec_for_archive(p)
            digests = codec.member_digests(p)
        except (
            OSError,
            ValueError,
            RecursionError,
            NotImplementedError,
            tarfile.TarError,
            zipfile.BadZipFile,
            zlib.error,
            EOFError,
        ):
            return False, arc_paths, before_stamps, {}, before_raw_hashes
        wrap_prefix = detect_archive_wrapper_prefix(digests.keys(), stem)
        if wrap_prefix:
            if not allow_wrapped:
                return False, arc_paths, before_stamps, {}, before_raw_hashes
            digests = {
                k[len(wrap_prefix) :]: v
                for k, v in digests.items()
                if k.startswith(wrap_prefix)
            }
        if sessions.EVENTS_MEMBER not in digests:
            return False, arc_paths, before_stamps, {}, before_raw_hashes
        if first_digests is None:
            first_digests = digests
        elif digests != first_digests:
            return False, arc_paths, before_stamps, {}, before_raw_hashes

    if first_digests is None:
        return False, arc_paths, before_stamps, {}, before_raw_hashes

    if (
        archive_set_for_id(archived_root, session_id) != arc_paths
        or any(file_stamp(p) != st for p, st in before_stamps.items())
    ):
        return False, arc_paths, before_stamps, {}, before_raw_hashes
    if capture_raw_hashes:
        try:
            if raw_file_hashes(arc_paths) != before_raw_hashes:
                return False, arc_paths, before_stamps, {}, before_raw_hashes
        except (OSError, SourceLayoutError):
            return False, arc_paths, before_stamps, {}, before_raw_hashes

    return True, arc_paths, before_stamps, first_digests, before_raw_hashes


def hash_live_tree(
    live_dir: Path, stamps: dict[str, FileStamp]
) -> dict[str, ArchiveMemberDigest] | None:
    """Hash every regular file in *stamps* under *live_dir*; return ``None`` on drift."""
    digests: dict[str, ArchiveMemberDigest] = {}
    for rel, st in sorted(stamps.items()):
        path = live_dir / Path(*rel.split("/"))
        try:
            dig = hash_regular_file(path, expected_size=st[2])
        except (OSError, SourceLayoutError):
            return None
        if dig is None:
            return None
        digests[rel] = dig
    return digests


def find_abandoned_retirement_dirs(
    source_path: Path, source_key: str
) -> list[dict[str, object]]:
    """Detect abandoned ``.corpus-retire-*`` staging directories for operator recovery."""
    findings: list[dict[str, object]] = []
    entries: list[tuple[str, Path, os.stat_result]] = []
    with os.scandir(source_path) as it:
        for dirent in it:
            if not dirent.name.startswith(".corpus-retire-"):
                continue
            child = source_path / dirent.name
            try:
                info = dirent.stat(follow_symlinks=False)
            except OSError:
                continue
            entries.append((dirent.name, child, info))
    for name, child, info in sorted(entries, key=lambda item: item[0]):
        linked = is_link_or_reparse(child, info.st_mode)
        is_dir = not linked and stat.S_ISDIR(info.st_mode)
        children: list[str] = []
        truncated = False
        if is_dir:
            try:
                with os.scandir(child) as cit:
                    for cdir in cit:
                        if len(children) >= _MAX_ABANDONED_CHILDREN:
                            truncated = True
                            break
                        children.append(cdir.name)
                children.sort()
            except OSError:
                truncated = True
        findings.append({
            "kind": "abandoned_retirement_dir",
            "source_key": source_key,
            "session_id": None,
            "path": str(child),
            "action": None,
            "details": {
                "dir_name": name,
                "is_link": linked,
                "is_dir": is_dir,
                "children": children,
                "truncated": truncated,
            },
        })
    return findings
