"""Read-only corpus audit across multi-format, multi-era synced session stores.

:func:`audit_corpus` is strictly read-only and never follows symlinks or
reparse points at source stores (`session-state/`, `archived/`) or journal
heads (`events.jsonl`). All archive inspection runs through the shared
bounded codecs in :mod:`agent_logger.sessions` / :mod:`agent_logger.session_codecs`.
"""

from __future__ import annotations

import hashlib
import io
import math
import os
import stat
import tarfile
import time
import zipfile
import zlib
from collections import Counter
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.analytics_pricing import detect_archive_wrapper_prefix
from agent_logger.journal_chain import (
    HEAD_SEGMENT,
    JournalChainStatus,
    inspect_journal_chain,
    is_plain_segment,
    live_segment_opener,
    segment_number,
)
from agent_logger.session_codecs import (
    MAX_ARCHIVE_BYTES,
    ArchiveMemberDigest,
)
from agent_logger.source_roots import ArchiveSource, SourceLayoutError, iter_archive_sources
from agent_logger.sync.provenance import existing_real_directory, is_link_or_reparse

CORPUS_AUDIT_SCHEMA = "agent-logger.corpus-audit"
CORPUS_NORMALIZE_SCHEMA = "agent-logger.corpus-normalize"
CORPUS_SCHEMA_VERSION = 1

DEFAULT_MIN_SETTLE_HOURS = 24.0
MAX_MIN_SETTLE_HOURS = 876_000.0  # 100 years
DEFAULT_JOURNAL_FILENAME = ".corpus-normalize-journal.jsonl"

#: Archive sidecars that may be materialized beside an archive for fast lookup.
EXTRACTABLE_SIDECARS: tuple[str, ...] = (
    *sessions.SIDECAR_MEMBERS,
    "usage-evidence.json",
)

#: Pure selector sidecars safe to prune when orphaned. Evidence-bearing
#: sidecars (``review-annotations.json``, ``usage-evidence.json``) are NEVER
#: auto-pruned because they may be the last surviving copy of session evidence.
PRUNABLE_ORPHAN_SIDECARS: frozenset[str] = frozenset({
    "workspace.yaml",
    "origin.json",
})

#: Known non-session lock/temp directories sometimes present inside
#: ``session-state/`` (reported read-only; never auto-pruned because active
#: writers such as ``agent-worktrees`` may hold locks there).
KNOWN_HOUSEKEEPING_DIRS: frozenset[str] = frozenset({
    ".agent-worktrees-locks",
    ".agent-worktrees-tmp",
    ".session-operation-locks",
})

#: Safe actions supported by :func:`agent_logger.corpus_normalize.normalize_corpus`.
NORMALIZE_ACTIONS: tuple[str, ...] = (
    "extract_missing_sidecars",
    "repack_wrapped_archive",
    "retire_identical_live_overlap",
    "prune_orphan_sidecars",
)

_MAX_TREE_FILES = 20_000
_MAX_SIDECAR_BYTES = 16 * 1024 * 1024

FileStamp = tuple[int, int, int, int]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_min_settle_hours(hours: float) -> int:
    """Validate *hours* (finite, non-negative, bounded) and return nanoseconds."""
    if isinstance(hours, bool) or not isinstance(hours, (int, float)):
        raise ValueError(f"min_settle_hours must be a finite number: {hours!r}")
    if not math.isfinite(hours) or hours < 0.0 or hours > MAX_MIN_SETTLE_HOURS:
        raise ValueError(
            f"min_settle_hours must be finite and in [0, {MAX_MIN_SETTLE_HOURS:g}]: {hours!r}"
        )
    return round(hours * 3600.0 * 1_000_000_000)


def _file_stamp(path: Path) -> FileStamp | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if is_link_or_reparse(path, info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _is_inuse_lock(rel_posix: str) -> bool:
    name = rel_posix.rsplit("/", 1)[-1]
    return name.startswith("inuse.") and name.endswith(".lock")


def _optional_real_store(path: Path) -> Path | None:
    """Return real non-link directory *path*, ``None`` if absent, else raise."""
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    real = existing_real_directory(path)
    if real is None:
        raise SourceLayoutError(f"unsafe or linked store directory: {path}")
    return real


def _snapshot_tree(root: Path) -> tuple[dict[str, FileStamp], bool, list[str]]:
    """Return ``(files_by_rel_posix, has_unsafe_link, lock_files)`` for *root*."""
    stamps: dict[str, FileStamp] = {}
    lock_files: list[str] = []
    has_unsafe = False

    if existing_real_directory(root) is None:
        return {}, True, []

    pending: list[tuple[Path, str]] = [(root, "")]
    while pending:
        cur_dir, prefix = pending.pop()
        try:
            entries = sorted(os.scandir(cur_dir), key=lambda e: e.name)
        except OSError:
            return stamps, True, lock_files
        for entry in entries:
            child = cur_dir / entry.name
            rel = f"{prefix}/{entry.name}" if prefix else entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                has_unsafe = True
                continue
            if is_link_or_reparse(child, info.st_mode):
                has_unsafe = True
                continue
            if stat.S_ISDIR(info.st_mode):
                pending.append((child, rel))
            elif stat.S_ISREG(info.st_mode):
                if len(stamps) >= _MAX_TREE_FILES:
                    has_unsafe = True
                    return stamps, has_unsafe, lock_files
                stamps[rel] = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
                if _is_inuse_lock(rel):
                    lock_files.append(rel)
            else:
                has_unsafe = True
    return stamps, has_unsafe, sorted(lock_files)


def _tree_is_settled(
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
    for rel, (_, _, _, mtime_ns) in stamps.items():
        if mtime_ns > cutoff_ns:
            return False, f"recently_modified:{rel}"
    return True, None


def _hash_live_tree(root: Path, stamps: dict[str, FileStamp]) -> dict[str, ArchiveMemberDigest]:
    digests: dict[str, ArchiveMemberDigest] = {}
    for rel in sorted(stamps):
        fpath = root / Path(*rel.split("/"))
        info = fpath.lstat()
        if is_link_or_reparse(fpath, info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise SourceLayoutError(f"live session file is not regular: {fpath}")
        hasher = hashlib.sha256()
        size = 0
        with fpath.open("rb") as fh:
            while chunk := fh.read(1024 * 1024):
                size += len(chunk)
                hasher.update(chunk)
        digests[rel] = ArchiveMemberDigest(size=size, sha256=hasher.hexdigest())
    return digests


def _parse_sidecar_filename(name: str) -> tuple[str, str] | None:
    for member in EXTRACTABLE_SIDECARS:
        suffix = f".{member}"
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)], member
    return None


def _is_journal_member(name: str) -> bool:
    return name == HEAD_SEGMENT or segment_number(name) is not None


def _inspect_archive_journal_chain_single_pass(
    archive: Path,
    *,
    wrapper_prefix: str = "",
) -> JournalChainStatus:
    """Inspect an archive's rotated journal chain in one bounded archive pass."""
    codec = sessions.codec_for_archive(archive)

    def _wanted(member: str) -> bool:
        if wrapper_prefix:
            return member.startswith(wrapper_prefix) and _is_journal_member(
                member[len(wrapper_prefix) :]
            )
        return _is_journal_member(member)

    raw_members = codec.read_members_bounded(archive, _wanted, max_bytes=MAX_ARCHIVE_BYTES)
    by_seg = {
        (k[len(wrapper_prefix) :] if wrapper_prefix else k): v
        for k, v in raw_members.items()
    }

    @contextmanager
    def _mem_opener(name: str) -> Iterator[Iterable[str] | None]:
        blob = by_seg.get(name)
        if blob is None:
            yield None
            return
        with io.TextIOWrapper(
            io.BytesIO(blob), encoding="utf-8", errors="replace", newline="\n"
        ) as text:
            yield text

    return inspect_journal_chain(_mem_opener)


def _archive_set_for_id(archived_root: Path, session_id: str) -> list[Path]:
    """Return every registered archive path for *session_id* inside *archived_root*."""
    found: list[Path] = []
    for suffix in sessions.archive_suffixes():
        cand = archived_root / f"{session_id}{suffix}"
        stamp = _file_stamp(cand)
        if stamp is not None and sessions.archive_stem(cand) == session_id:
            found.append(cand)
    return sorted(found, key=lambda p: p.name)


def _verify_all_archives_agree(
    archived_root: Path, session_id: str
) -> tuple[bool, list[Path], dict[str, ArchiveMemberDigest]]:
    """Verify every registered canonical archive for *session_id* is readable and identical."""
    arc_paths = _archive_set_for_id(archived_root, session_id)
    if not arc_paths:
        return False, [], {}
    expected: dict[str, ArchiveMemberDigest] | None = None
    for arc_path in arc_paths:
        codec = sessions.codec_for_archive(arc_path)
        digests = codec.member_digests(arc_path)
        if sessions.EVENTS_MEMBER not in digests:
            return False, arc_paths, {}
        if expected is None:
            expected = digests
        elif digests != expected:
            return False, arc_paths, {}
    return True, arc_paths, expected or {}


def _record_journal_finding(
    findings: list[dict[str, Any]],
    *,
    source_key: str,
    session_id: str,
    path: Path,
    storage_kind: str,
    chain: JournalChainStatus,
) -> bool:
    if chain.complete:
        return False
    findings.append({
        "kind": "broken_journal_chain",
        "source_key": source_key,
        "session_id": session_id,
        "path": str(path),
        "action": None,
        "details": {
            "storage_kind": storage_kind,
            "present_segments": list(chain.segments),
            "missing_predecessor": chain.missing_predecessor,
            "invalid_predecessor": chain.invalid_predecessor,
            "limit_exceeded": chain.limit_exceeded,
        },
    })
    return True


def _audit_source(
    source: ArchiveSource,
    *,
    now_ns: int,
    min_settle_ns: int,
    ignore_stale_locks: bool,
    writers_quiesced: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    source.validate()
    findings: list[dict[str, Any]] = []
    live_root = _optional_real_store(source.path / "session-state")
    archived_root = _optional_real_store(source.path / "archived")

    inferred_venue = (
        source.identity.venue_kind
        if source.identity is not None
        else (
            "codespace"
            if source.layout == "codespace"
            else "container"
            if source.layout == "container"
            else "unknown"
        )
    )
    stats: dict[str, Any] = {
        "source_key": source.key,
        "layout": source.layout,
        "venue_kind": inferred_venue,
        "live_sessions": 0,
        "archived_sessions": 0,
        "evidence_only_dirs": 0,
        "empty_or_stub_dirs": 0,
        "housekeeping_dirs": 0,
        "overlaps": 0,
        "broken_journal_chains": 0,
    }

    if source.key.startswith((".codespaces/", ".codespaces-live/")):
        findings.append({
            "kind": "legacy_codespace_namespace",
            "source_key": source.key,
            "session_id": None,
            "path": str(source.path),
            "action": None,
            "details": {"layout": source.layout},
        })

    replacement_dir = source.path / ".session-sync-replacement"
    if replacement_dir.exists():
        findings.append({
            "kind": "leftover_replacement_dir",
            "source_key": source.key,
            "session_id": None,
            "path": str(replacement_dir),
            "action": None,
            "details": {},
        })

    live_sessions: dict[str, Path] = {}
    if live_root is not None:
        for entry in sorted(live_root.iterdir(), key=lambda p: p.name):
            info = entry.lstat()
            if is_link_or_reparse(entry, info.st_mode):
                raise SourceLayoutError(f"linked entry in session-state: {entry}")
            if not stat.S_ISDIR(info.st_mode):
                continue
            name = entry.name
            if name in KNOWN_HOUSEKEEPING_DIRS:
                stats["housekeeping_dirs"] += 1
                findings.append({
                    "kind": "housekeeping_dir_in_session_state",
                    "source_key": source.key,
                    "session_id": None,
                    "path": str(entry),
                    "action": None,
                    "details": {"dir_name": name},
                })
                continue

            events_file = entry / sessions.EVENTS_MEMBER
            if events_file.exists() or events_file.is_symlink():
                if not is_plain_segment(events_file):
                    raise SourceLayoutError(f"linked or non-regular journal head: {events_file}")
                live_sessions[name] = entry
                stats["live_sessions"] += 1
                chain = inspect_journal_chain(live_segment_opener(entry))
                if _record_journal_finding(
                    findings,
                    source_key=source.key,
                    session_id=name,
                    path=entry,
                    storage_kind="live",
                    chain=chain,
                ):
                    stats["broken_journal_chains"] += 1
            elif _file_stamp(entry / "usage-evidence.json") is not None:
                stats["evidence_only_dirs"] += 1
                findings.append({
                    "kind": "evidence_only_session",
                    "source_key": source.key,
                    "session_id": name,
                    "path": str(entry),
                    "action": None,
                    "details": {"has_usage_evidence": True},
                })
            else:
                stats["empty_or_stub_dirs"] += 1
                findings.append({
                    "kind": "empty_or_stub_dir",
                    "source_key": source.key,
                    "session_id": name,
                    "path": str(entry),
                    "action": None,
                    "details": {"is_staging_remnant": ".stg-" in name},
                })

    archives_by_id: dict[str, list[Path]] = {}
    sidecars_found: list[tuple[str, str, Path]] = []
    if archived_root is not None:
        for entry in sorted(archived_root.iterdir(), key=lambda p: p.name):
            info = entry.lstat()
            if is_link_or_reparse(entry, info.st_mode):
                raise SourceLayoutError(f"linked entry in archived store: {entry}")
            if not stat.S_ISREG(info.st_mode):
                continue
            stem = sessions.archive_stem(entry)
            if stem is not None:
                archives_by_id.setdefault(stem, []).append(entry)
            else:
                parsed = _parse_sidecar_filename(entry.name)
                if parsed is not None:
                    sidecars_found.append((parsed[0], parsed[1], entry))

    stats["archived_sessions"] = len(archives_by_id)

    for sid, member, sc_path in sidecars_found:
        if sid in archives_by_id:
            continue
        if member in PRUNABLE_ORPHAN_SIDECARS:
            stamp = _file_stamp(sc_path)
            settled = stamp is not None and stamp[3] <= (now_ns - min_settle_ns)
            findings.append({
                "kind": "orphan_archive_sidecar",
                "source_key": source.key,
                "session_id": sid,
                "path": str(sc_path),
                "action": "prune_orphan_sidecars",
                "settled": settled,
                "settle_reason": None if settled else "recently_modified",
                "details": {"member": member},
            })
        else:
            findings.append({
                "kind": "orphan_evidence_sidecar",
                "source_key": source.key,
                "session_id": sid,
                "path": str(sc_path),
                "action": None,
                "details": {"member": member, "preserved": True},
            })

    for sid, arc_paths in sorted(archives_by_id.items()):
        arc_digests_map: dict[Path, dict[str, ArchiveMemberDigest]] = {}
        wrapped_paths: dict[Path, str] = {}
        read_errors = 0

        for arc_path in arc_paths:
            try:
                codec = sessions.codec_for_archive(arc_path)
                digests = codec.member_digests(arc_path)
                wrap_prefix = detect_archive_wrapper_prefix(digests.keys(), sid)
                if wrap_prefix:
                    wrapped_paths[arc_path] = wrap_prefix
                    arc_stamp = _file_stamp(arc_path)
                    arc_settled = (
                        arc_stamp is not None and arc_stamp[3] <= (now_ns - min_settle_ns)
                    )
                    findings.append({
                        "kind": "wrapped_archive",
                        "source_key": source.key,
                        "session_id": sid,
                        "path": str(arc_path),
                        "action": "repack_wrapped_archive",
                        "settled": arc_settled,
                        "settle_reason": None if arc_settled else "recently_modified",
                        "details": {
                            "codec": codec.name,
                            "member_count": len(digests),
                        },
                    })
                    chain = _inspect_archive_journal_chain_single_pass(
                        arc_path, wrapper_prefix=wrap_prefix
                    )
                    if _record_journal_finding(
                        findings,
                        source_key=source.key,
                        session_id=sid,
                        path=arc_path,
                        storage_kind="archive",
                        chain=chain,
                    ):
                        stats["broken_journal_chains"] += 1
                    continue

                if sessions.EVENTS_MEMBER not in digests:
                    raise ValueError(f"session archive lacks {sessions.EVENTS_MEMBER}")
                arc_digests_map[arc_path] = digests

                chain = _inspect_archive_journal_chain_single_pass(arc_path)
                if _record_journal_finding(
                    findings,
                    source_key=source.key,
                    session_id=sid,
                    path=arc_path,
                    storage_kind="archive",
                    chain=chain,
                ):
                    stats["broken_journal_chains"] += 1
            except (
                OSError, ValueError, tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError,
            ) as exc:
                read_errors += 1
                findings.append({
                    "kind": "archive_read_error",
                    "source_key": source.key,
                    "session_id": sid,
                    "path": str(arc_path),
                    "action": None,
                    "details": {"error": str(exc)},
                })

        all_canonical_readable = (
            read_errors == 0
            and not wrapped_paths
            and len(arc_digests_map) == len(arc_paths)
            and bool(arc_digests_map)
        )
        ordered_arcs = list(arc_digests_map.items())
        all_archives_agree = all_canonical_readable and all(
            d == ordered_arcs[0][1] for _, d in ordered_arcs[1:]
        )

        if len(ordered_arcs) > 1:
            same = all(d == ordered_arcs[0][1] for _, d in ordered_arcs[1:])
            findings.append({
                "kind": (
                    "same_store_format_overlap_identical"
                    if same
                    else "same_store_format_overlap_divergent"
                ),
                "source_key": source.key,
                "session_id": sid,
                "path": str(archived_root),
                "action": None,
                "details": {"archives": [p.name for p, _ in ordered_arcs]},
            })

        # Queue at most ONE shared sidecar repair per ID, only when EVERY
        # representation for this ID is readable, canonical, and byte-identical.
        if all_archives_agree and archived_root is not None:
            primary_arc, agreed_digests = ordered_arcs[0]
            missing_sc = [
                m
                for m in EXTRACTABLE_SIDECARS
                if m in agreed_digests and _file_stamp(archived_root / f"{sid}.{m}") is None
            ]
            if missing_sc:
                findings.append({
                    "kind": "missing_archive_sidecar",
                    "source_key": source.key,
                    "session_id": sid,
                    "path": str(primary_arc),
                    "action": "extract_missing_sidecars",
                    "settled": True,
                    "details": {
                        "missing_members": missing_sc,
                        "verified_archive_count": len(ordered_arcs),
                    },
                })

        if sid in live_sessions and arc_paths:
            stats["overlaps"] += 1
            live_dir = live_sessions[sid]
            if not all_archives_agree:
                findings.append({
                    "kind": "live_archive_overlap_divergent",
                    "source_key": source.key,
                    "session_id": sid,
                    "path": str(live_dir),
                    "action": None,
                    "details": {
                        "reason": "archive_set_unreadable_wrapped_or_divergent",
                        "archives": [p.name for p in arc_paths],
                    },
                })
                continue

            primary_arc, arc_digests = ordered_arcs[0]
            stamps, has_unsafe, locks = _snapshot_tree(live_dir)
            settled, settle_reason = _tree_is_settled(
                stamps,
                locks,
                now_ns=now_ns,
                min_settle_ns=min_settle_ns,
                ignore_stale_locks=ignore_stale_locks,
            )
            if has_unsafe:
                findings.append({
                    "kind": "live_archive_overlap_divergent",
                    "source_key": source.key,
                    "session_id": sid,
                    "path": str(live_dir),
                    "action": None,
                    "details": {
                        "archive_path": str(primary_arc),
                        "reason": "unsafe_or_linked_live_entry",
                    },
                })
                continue

            live_digests = _hash_live_tree(live_dir, stamps)
            comparable_live = {
                k: v
                for k, v in live_digests.items()
                if not (ignore_stale_locks and _is_inuse_lock(k))
            }
            extra_in_live = sorted(k for k in comparable_live if k not in arc_digests)
            mismatched = sorted(
                k
                for k, v in comparable_live.items()
                if k in arc_digests and arc_digests[k] != v
            )
            if not extra_in_live and not mismatched and sessions.EVENTS_MEMBER in comparable_live:
                can_retire = settled and writers_quiesced
                effective_reason = (
                    settle_reason
                    if not settled
                    else ("writers_not_quiesced" if not writers_quiesced else None)
                )
                findings.append({
                    "kind": "live_archive_overlap_identical",
                    "source_key": source.key,
                    "session_id": sid,
                    "path": str(live_dir),
                    "action": "retire_identical_live_overlap",
                    "settled": can_retire,
                    "settle_reason": effective_reason,
                    "details": {
                        "archive_path": str(primary_arc),
                        "verified_archive_count": len(ordered_arcs),
                        "live_file_count": len(comparable_live),
                        "lock_files": locks,
                    },
                })
            else:
                findings.append({
                    "kind": "live_archive_overlap_divergent",
                    "source_key": source.key,
                    "session_id": sid,
                    "path": str(live_dir),
                    "action": None,
                    "details": {
                        "archive_path": str(primary_arc),
                        "extra_in_live": extra_in_live[:20],
                        "mismatched": mismatched[:20],
                    },
                })

    return stats, findings


def audit_corpus(
    root: Path,
    *,
    source_filter: str | None = None,
    min_settle_hours: float = DEFAULT_MIN_SETTLE_HOURS,
    ignore_stale_locks: bool = False,
    writers_quiesced: bool = False,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Perform a strictly read-only audit of a multi-source session corpus."""
    min_settle_ns = validate_min_settle_hours(min_settle_hours)
    resolved = root.expanduser().resolve()
    now_ns = int((now_epoch if now_epoch is not None else time.time()) * 1_000_000_000)

    sources_out: list[dict[str, Any]] = []
    all_findings: list[dict[str, Any]] = []
    errors: list[str] = []

    def _on_error(key: str, exc: OSError | ValueError) -> None:
        errors.append(f"{key}: {exc}")
        all_findings.append({
            "kind": "source_error",
            "source_key": key,
            "session_id": None,
            "path": str(resolved / key),
            "action": None,
            "details": {"error": str(exc)},
        })

    for source in iter_archive_sources(resolved, on_error=_on_error):
        if source_filter and source.key != source_filter:
            continue
        try:
            stats, s_findings = _audit_source(
                source,
                now_ns=now_ns,
                min_settle_ns=min_settle_ns,
                ignore_stale_locks=ignore_stale_locks,
                writers_quiesced=writers_quiesced,
            )
        except (OSError, ValueError) as exc:
            _on_error(source.key, exc)
            continue
        sources_out.append(stats)
        all_findings.extend(s_findings)

    counts_by_kind = dict(sorted(Counter(f["kind"] for f in all_findings).items()))
    counts_by_action = dict(
        sorted(Counter(f["action"] for f in all_findings if f.get("action")).items())
    )
    return {
        "schema": CORPUS_AUDIT_SCHEMA,
        "version": CORPUS_SCHEMA_VERSION,
        "root": str(resolved),
        "audited_at": _utcnow_iso(),
        "min_settle_hours": min_settle_hours,
        "ignore_stale_locks": ignore_stale_locks,
        "writers_quiesced": writers_quiesced,
        "source_count": len(sources_out),
        "sources": sources_out,
        "finding_counts": counts_by_kind,
        "actionable_counts": counts_by_action,
        "findings": all_findings,
        "errors": errors,
    }
