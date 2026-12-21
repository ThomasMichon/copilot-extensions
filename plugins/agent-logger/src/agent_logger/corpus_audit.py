"""Read-only corpus audit and opt-in settled-source layout normalization.

Long-lived synced session corpora accumulate layout and capture evolution:
compressed ``.tar.gz`` and ``.zip`` cold archives, legacy ``<id>/``-wrapped
archives, missing or orphan uncompressed selector sidecars, overlapping live
and archived copies, rotated ``events.<n>.jsonl`` chains with missing
predecessors, legacy ``.codespaces`` / ``.codespaces-live`` namespaces,
evidence-only directories (``usage-evidence.json`` without ``events.jsonl``),
and non-session lock/temp housekeeping directories accidentally synced into
``session-state/``.

:func:`audit_corpus` is strictly read-only. :func:`normalize_corpus` defaults
to ``apply=False`` (dry-run). When ``apply=True``, every destructive or
in-place mutation enforces:

- **Settled-source verification:** Live session retirement requires every
  source file to be older than ``min_settle_hours`` and free of active lock
  files (unless stale locks are explicitly allowed by the caller).
- **Pre/post snapshot checks:** Every file's ``(st_dev, st_ino, st_size,
  st_mtime_ns)`` is captured before staging/verification and re-checked
  immediately before retiring or replacing the source. Any append, rotation,
  or edit observed between audit, staging, and verification aborts retirement
  for that session.
- **Worktree-state preservation:** Typed ``worktree-state`` namespaces are
  never entered or deleted (:func:`require_disposable_tree`).
- **Conflict preservation:** Divergent same-ID overlaps are reported as
  conflicts and never overwritten or retired.
- **Append-only audit journal:** Every ``--apply`` operation appends a JSONL
  record describing the action, target, digests, and outcome.
"""

from __future__ import annotations

import gzip
import hashlib
import io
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
from agent_logger.journal_chain import inspect_journal_chain, live_segment_opener
from agent_logger.session_codecs import (
    MAX_ARCHIVE_BYTES,
    MAX_ARCHIVE_INPUT_BYTES,
    MAX_ARCHIVE_MEMBER_BYTES,
    MAX_ARCHIVE_MEMBERS,
    ArchiveMemberDigest,
    _validate_member_name,
)
from agent_logger.source_roots import ArchiveSource, iter_archive_sources
from agent_logger.sync.provenance import existing_real_directory, is_link_or_reparse

CORPUS_AUDIT_SCHEMA = "agent-logger.corpus-audit"
CORPUS_NORMALIZE_SCHEMA = "agent-logger.corpus-normalize"
CORPUS_SCHEMA_VERSION = 1

DEFAULT_MIN_SETTLE_HOURS = 24.0
DEFAULT_JOURNAL_FILENAME = ".corpus-normalize-journal.jsonl"

#: Archive sidecars that may be materialized beside an archive for fast lookup.
EXTRACTABLE_SIDECARS: tuple[str, ...] = (
    *sessions.SIDECAR_MEMBERS,
    "usage-evidence.json",
)

#: Known non-session lock/temp housekeeping directories sometimes synced into
#: ``session-state/`` by older clients.
KNOWN_HOUSEKEEPING_DIRS: frozenset[str] = frozenset({
    ".agent-worktrees-locks",
    ".agent-worktrees-tmp",
    ".session-operation-locks",
})

#: All actions supported by :func:`normalize_corpus`.
NORMALIZE_ACTIONS: tuple[str, ...] = (
    "extract_missing_sidecars",
    "repack_wrapped_archive",
    "retire_identical_live_overlap",
    "prune_orphan_sidecars",
    "prune_housekeeping_dirs",
)

_MAX_TREE_FILES = 20_000
_MAX_SIDECAR_BYTES = 16 * 1024 * 1024

FileStamp = tuple[int, int, int, int]


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _snapshot_tree(root: Path) -> tuple[dict[str, FileStamp], bool, list[str]]:
    """Return ``(files_by_rel_posix, has_unsafe_link, lock_files)`` for *root*."""
    stamps: dict[str, FileStamp] = {}
    lock_files: list[str] = []
    has_unsafe = False

    real = existing_real_directory(root)
    if real is None:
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
        hasher = hashlib.sha256()
        size = 0
        with fpath.open("rb") as fh:
            while chunk := fh.read(1024 * 1024):
                size += len(chunk)
                hasher.update(chunk)
        digests[rel] = ArchiveMemberDigest(size=size, sha256=hasher.hexdigest())
    return digests


def _inspect_wrapped_archive(archive: Path, session_id: str) -> tuple[bool, list[str]]:
    """Detect a legacy archive whose regular members all sit under ``<session_id>/``.

    Returns ``(is_wrapped, stripped_member_names)``. Canonical archives (where
    ``events.jsonl`` is already at the archive root) return ``(False, [])``.
    """
    codec = sessions.codec_for_archive(archive)
    prefix = f"{session_id}/"
    raw_names: list[str] = []

    if codec.name == "zip":
        if archive.stat().st_size > MAX_ARCHIVE_INPUT_BYTES:
            raise ValueError("session archive exceeds input byte budget")
        with zipfile.ZipFile(archive, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ARCHIVE_MEMBERS:
                raise ValueError("session archive exceeds member budget")
            for info in infos:
                if info.flag_bits & 1:
                    raise ValueError("encrypted session ZIP member")
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise ValueError("unsupported session ZIP compression")
                kind = stat.S_IFMT(info.external_attr >> 16)
                if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ValueError("non-regular session ZIP member")
                norm = _validate_member_name(info.orig_filename)
                if info.is_dir():
                    continue
                if info.file_size < 0 or info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
                    raise ValueError("session archive member exceeds byte budget")
                raw_names.append(norm)
    elif codec.name == "targz":
        if archive.stat().st_size > MAX_ARCHIVE_INPUT_BYTES:
            raise ValueError("session archive exceeds input byte budget")
        with (
            archive.open("rb") as raw_fh,
            gzip.GzipFile(fileobj=raw_fh, mode="rb") as gz,
            tarfile.open(fileobj=gz, mode="r|") as tf,
        ):
            count = 0
            for member in tf:
                count += 1
                if count > MAX_ARCHIVE_MEMBERS:
                    raise ValueError("session archive exceeds member budget")
                norm = _validate_member_name(member.name)
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError("non-regular session tar member")
                if member.size < 0 or member.size > MAX_ARCHIVE_MEMBER_BYTES:
                    raise ValueError("session archive member exceeds byte budget")
                raw_names.append(norm)
    else:
        raw_names = [m for m in codec.list_members(archive)]

    if not raw_names or sessions.EVENTS_MEMBER in raw_names:
        return False, []
    if not all(name.startswith(prefix) and len(name) > len(prefix) for name in raw_names):
        return False, []
    stripped = [_validate_member_name(name[len(prefix) :]) for name in raw_names]
    if sessions.EVENTS_MEMBER not in stripped:
        return False, []
    if len(set(stripped)) != len(stripped):
        return False, []
    return True, sorted(stripped)


def _extract_wrapped_to_dir(
    archive: Path, session_id: str, dest_dir: Path
) -> dict[str, ArchiveMemberDigest]:
    """Safely extract stripped ``<session_id>/...`` members into *dest_dir*."""
    codec = sessions.codec_for_archive(archive)
    prefix = f"{session_id}/"
    digests: dict[str, ArchiveMemberDigest] = {}
    total_bytes = 0

    def _write_member(stripped_name: str, stream: Any, expected_size: int | None) -> None:
        nonlocal total_bytes
        out_path = dest_dir / Path(*stripped_name.split("/"))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        hasher = hashlib.sha256()
        size = 0
        with out_path.open("wb") as out_fh:
            while chunk := stream.read(1024 * 1024):
                size += len(chunk)
                total_bytes += len(chunk)
                if size > MAX_ARCHIVE_MEMBER_BYTES or total_bytes > MAX_ARCHIVE_BYTES:
                    raise ValueError("wrapped archive exceeds extraction byte budget")
                hasher.update(chunk)
                out_fh.write(chunk)
        if expected_size is not None and size != expected_size:
            raise ValueError(f"truncated wrapped member: {stripped_name}")
        digests[stripped_name] = ArchiveMemberDigest(size=size, sha256=hasher.hexdigest())

    if codec.name == "zip":
        with zipfile.ZipFile(archive, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                norm = _validate_member_name(info.orig_filename)
                if not norm.startswith(prefix):
                    raise ValueError(f"unexpected non-wrapped member: {norm!r}")
                stripped = _validate_member_name(norm[len(prefix) :])
                with zf.open(info, "r") as src:
                    _write_member(stripped, src, info.file_size)
    elif codec.name == "targz":
        with (
            archive.open("rb") as raw_fh,
            gzip.GzipFile(fileobj=raw_fh, mode="rb") as gz,
            tarfile.open(fileobj=gz, mode="r|") as tf,
        ):
            for member in tf:
                if member.isdir():
                    continue
                if not member.isfile():
                    raise ValueError("non-regular member in wrapped tar archive")
                norm = _validate_member_name(member.name)
                if not norm.startswith(prefix):
                    raise ValueError(f"unexpected non-wrapped member: {norm!r}")
                stripped = _validate_member_name(norm[len(prefix) :])
                src = tf.extractfile(member)
                if src is None:
                    raise ValueError(f"missing wrapped tar member: {norm!r}")
                with src:
                    _write_member(stripped, src, member.size)
    else:
        raise ValueError(f"cannot repack wrapped archive with codec {codec.name!r}")

    return digests


def _inspect_archive_journal_chain(archive: Path) -> tuple[int, str | None]:
    codec = sessions.codec_for_archive(archive)

    @contextmanager
    def _opener(name: str) -> Iterator[Iterable[str] | None]:
        with codec.open_member(archive, name) as raw:
            if raw is None:
                yield None
                return
            with io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="\n") as text:
                yield text

    status = inspect_journal_chain(_opener)
    return status.segment_count, status.missing_predecessor


def _parse_sidecar_filename(name: str) -> tuple[str, str] | None:
    for member in EXTRACTABLE_SIDECARS:
        suffix = f".{member}"
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)], member
    return None


def _audit_source(
    source: ArchiveSource,
    *,
    now_ns: int,
    min_settle_ns: int,
    ignore_stale_locks: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    findings: list[dict[str, Any]] = []
    live_root = source.path / "session-state"
    archived_root = source.path / "archived"

    stats: dict[str, Any] = {
        "source_key": source.key,
        "layout": source.layout,
        "venue_kind": source.identity.venue_kind if source.identity else (
            "codespace"
            if source.layout == "codespace"
            else "container"
            if source.layout == "container"
            else "machine"
        ),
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
    if live_root.is_dir():
        for entry in sorted(live_root.iterdir(), key=lambda p: p.name):
            try:
                info = entry.lstat()
            except OSError:
                continue
            if is_link_or_reparse(entry, info.st_mode) or not stat.S_ISDIR(info.st_mode):
                continue
            name = entry.name
            if name in KNOWN_HOUSEKEEPING_DIRS:
                stats["housekeeping_dirs"] += 1
                stamps, has_unsafe, locks = _snapshot_tree(entry)
                settled, settle_reason = _tree_is_settled(
                    stamps,
                    locks,
                    now_ns=now_ns,
                    min_settle_ns=min_settle_ns,
                    ignore_stale_locks=True,
                )
                findings.append({
                    "kind": "housekeeping_dir_in_session_state",
                    "source_key": source.key,
                    "session_id": None,
                    "path": str(entry),
                    "action": "prune_housekeeping_dirs",
                    "settled": settled and not has_unsafe,
                    "settle_reason": "unsafe_link" if has_unsafe else settle_reason,
                    "details": {"dir_name": name, "file_count": len(stamps)},
                })
                continue

            events_file = entry / sessions.EVENTS_MEMBER
            if events_file.is_file():
                live_sessions[name] = entry
                stats["live_sessions"] += 1
                chain = inspect_journal_chain(live_segment_opener(entry))
                if chain.missing_predecessor is not None:
                    stats["broken_journal_chains"] += 1
                    findings.append({
                        "kind": "broken_journal_chain",
                        "source_key": source.key,
                        "session_id": name,
                        "path": str(entry),
                        "action": None,
                        "details": {
                            "storage_kind": "live",
                            "present_segments": list(chain.segments),
                            "missing_predecessor": chain.missing_predecessor,
                        },
                    })
            elif (entry / "usage-evidence.json").is_file():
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
    if archived_root.is_dir():
        for entry in sorted(archived_root.iterdir(), key=lambda p: p.name):
            try:
                info = entry.lstat()
            except OSError:
                continue
            if is_link_or_reparse(entry, info.st_mode) or not stat.S_ISREG(info.st_mode):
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
        if sid not in archives_by_id:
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

    for sid, arc_paths in sorted(archives_by_id.items()):
        arc_digests_map: dict[Path, dict[str, ArchiveMemberDigest]] = {}
        wrapped_flags: dict[Path, list[str]] = {}
        for arc_path in arc_paths:
            try:
                is_wrapped, stripped = _inspect_wrapped_archive(arc_path, sid)
                if is_wrapped:
                    wrapped_flags[arc_path] = stripped
                    findings.append({
                        "kind": "wrapped_archive",
                        "source_key": source.key,
                        "session_id": sid,
                        "path": str(arc_path),
                        "action": "repack_wrapped_archive",
                        "settled": True,
                        "details": {
                            "codec": sessions.codec_for_archive(arc_path).name,
                            "member_count": len(stripped),
                        },
                    })
                    continue
                codec = sessions.codec_for_archive(arc_path)
                digests = codec.member_digests(arc_path)
                arc_digests_map[arc_path] = digests

                missing_sc = [
                    m
                    for m in EXTRACTABLE_SIDECARS
                    if m in digests and not (archived_root / f"{sid}.{m}").is_file()
                ]
                if missing_sc:
                    findings.append({
                        "kind": "missing_archive_sidecar",
                        "source_key": source.key,
                        "session_id": sid,
                        "path": str(arc_path),
                        "action": "extract_missing_sidecars",
                        "settled": True,
                        "details": {"missing_members": missing_sc},
                    })

                if sessions.EVENTS_MEMBER in digests:
                    _, missing_pred = _inspect_archive_journal_chain(arc_path)
                    if missing_pred is not None:
                        stats["broken_journal_chains"] += 1
                        findings.append({
                            "kind": "broken_journal_chain",
                            "source_key": source.key,
                            "session_id": sid,
                            "path": str(arc_path),
                            "action": None,
                            "details": {
                                "storage_kind": "archive",
                                "missing_predecessor": missing_pred,
                            },
                        })
            except (
                OSError, ValueError, tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError,
            ) as exc:
                findings.append({
                    "kind": "archive_read_error",
                    "source_key": source.key,
                    "session_id": sid,
                    "path": str(arc_path),
                    "action": None,
                    "details": {"error": str(exc)},
                })

        if len(arc_digests_map) > 1:
            ordered = list(arc_digests_map.items())
            first_digests = ordered[0][1]
            same = all(d == first_digests for _, d in ordered[1:])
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
                "details": {"archives": [p.name for p, _ in ordered]},
            })

        if sid in live_sessions and arc_digests_map:
            stats["overlaps"] += 1
            live_dir = live_sessions[sid]
            primary_arc, arc_digests = next(iter(arc_digests_map.items()))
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
                findings.append({
                    "kind": "live_archive_overlap_identical",
                    "source_key": source.key,
                    "session_id": sid,
                    "path": str(live_dir),
                    "action": "retire_identical_live_overlap",
                    "settled": settled,
                    "settle_reason": settle_reason,
                    "details": {
                        "archive_path": str(primary_arc),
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
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Perform a strictly read-only audit of a multi-source session corpus."""
    resolved = root.expanduser().resolve()
    now_ns = int((now_epoch if now_epoch is not None else time.time()) * 1_000_000_000)
    min_settle_ns = int(max(0.0, min_settle_hours) * 3600.0 * 1_000_000_000)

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
        stats, s_findings = _audit_source(
            source,
            now_ns=now_ns,
            min_settle_ns=min_settle_ns,
            ignore_stale_locks=ignore_stale_locks,
        )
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
        "source_count": len(sources_out),
        "sources": sources_out,
        "finding_counts": counts_by_kind,
        "actionable_counts": counts_by_action,
        "findings": all_findings,
        "errors": errors,
    }


