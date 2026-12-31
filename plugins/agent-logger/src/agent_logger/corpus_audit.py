"""Read-only corpus audit across multi-format, multi-era synced session stores.

:func:`audit_corpus` is strictly read-only and never follows symlinks or
reparse points at source stores (``session-state/``, ``archived/``) or journal
heads (``events.jsonl``). All archive inspection runs through the shared
bounded codecs in :mod:`agent_logger.sessions` / :mod:`agent_logger.session_codecs`
and bounded-memory streaming in :mod:`agent_logger.analytics_io`.
"""

from __future__ import annotations

import math
import os
import stat
import tarfile
import time
import zipfile
import zlib
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.analytics_archive_io import (
    audit_archive_single_pass,
    store_is_case_insensitive,
)
from agent_logger.chronicle.source import _has_active_replacement
from agent_logger.corpus_audit_fs import (
    _MAX_TREE_FILES,
    READER_PREFERRED_SIDECARS,
    FileStamp,
    find_abandoned_retirement_dirs,
    serialize_stamps,
)
from agent_logger.corpus_audit_fs import (
    compare_live_to_archive as _compare_live_to_archive,
)
from agent_logger.corpus_audit_fs import (
    file_stamp as _file_stamp,
)
from agent_logger.corpus_audit_fs import (
    optional_real_store as _optional_real_store,
)
from agent_logger.corpus_audit_fs import (
    parse_sidecar_filename as _parse_sidecar_filename,
)
from agent_logger.corpus_audit_fs import (
    sidecars_agree_with_archive as _sidecars_agree_with_archive,
)
from agent_logger.corpus_audit_fs import (
    snapshot_tree as _snapshot_tree,
)
from agent_logger.corpus_audit_fs import (
    tree_is_settled as _tree_is_settled,
)
from agent_logger.journal_chain import (
    JournalChainStatus,
    inspect_journal_chain,
    is_plain_segment,
    live_segment_opener,
    segment_number,
)
from agent_logger.session_codecs import ArchiveMemberDigest
from agent_logger.source_roots import ArchiveSource, SourceLayoutError, iter_archive_sources
from agent_logger.sync.provenance import existing_real_directory, is_link_or_reparse
from agent_logger.sync.worktree_state_preservation import (
    WorktreeStatePreservationError,
    require_disposable_tree,
)

CORPUS_AUDIT_SCHEMA = "agent-logger.corpus-audit"
CORPUS_SCHEMA_VERSION = 1

DEFAULT_MIN_SETTLE_HOURS = 24.0
MAX_MIN_SETTLE_HOURS = 876_000.0  # 100 years

#: Archive sidecars recognized by :func:`agent_logger.sessions.read_member`
#: that may be materialized beside an archive for fast lookup.
EXTRACTABLE_SIDECARS: tuple[str, ...] = sessions.SIDECAR_MEMBERS

#: Sidecar filenames recognized during orphan detection (includes
#: ``usage-evidence.json`` so orphaned accounting evidence is reported).
RECOGNIZED_SIDECARS: tuple[str, ...] = READER_PREFERRED_SIDECARS

#: Known non-session lock/temp directories sometimes present inside
#: ``session-state/`` (reported read-only; never auto-pruned because active
#: writers such as ``agent-worktrees`` may hold locks there).
KNOWN_HOUSEKEEPING_DIRS: frozenset[str] = frozenset({
    ".agent-worktrees-locks",
    ".agent-worktrees-tmp",
    ".session-operation-locks",
})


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


def _record_journal_finding(
    findings: list[dict[str, Any]],
    *,
    source_key: str,
    session_id: str,
    path: Path,
    storage_kind: str,
    chain: JournalChainStatus,
) -> bool:
    if chain.complete is not False:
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
    include_stamps: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    source.validate()
    findings: list[dict[str, Any]] = []
    source_errors: list[str] = []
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

    has_active_replacement = _has_active_replacement(source.path)
    replacement_dir = source.path / ".session-sync-replacement"
    if replacement_dir.exists() or replacement_dir.is_symlink():
        findings.append({
            "kind": "leftover_replacement_dir",
            "source_key": source.key,
            "session_id": None,
            "path": str(replacement_dir),
            "action": None,
            "details": {"active_replacement": has_active_replacement},
        })
    findings.extend(find_abandoned_retirement_dirs(source.path, source.key))

    live_ci = store_is_case_insensitive(live_root) if live_root is not None else False
    arc_ci = store_is_case_insensitive(archived_root) if archived_root is not None else False
    cross_ci = live_ci and arc_ci

    def _cross_key(raw_id: str) -> str:
        return raw_id.casefold() if cross_ci else raw_id

    def _arc_key(raw_id: str) -> str:
        return raw_id.casefold() if arc_ci else raw_id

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
                live_sessions[_cross_key(name)] = entry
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
            else:
                rotated_segs: list[tuple[int, str]] = []
                dir_budget_exceeded = False
                scanned = 0
                with os.scandir(entry) as it:
                    for dirent in it:
                        scanned += 1
                        if scanned > _MAX_TREE_FILES:
                            dir_budget_exceeded = True
                            break
                        seg_num = segment_number(dirent.name)
                        if seg_num is None:
                            continue
                        child = entry / dirent.name
                        cinfo = dirent.stat(follow_symlinks=False)
                        if is_link_or_reparse(child, cinfo.st_mode) or not stat.S_ISREG(
                            cinfo.st_mode
                        ):
                            raise SourceLayoutError(
                                f"linked or non-regular rotated journal segment: {child}"
                            )
                        rotated_segs.append((seg_num, dirent.name))
                if rotated_segs:
                    live_sessions[_cross_key(name)] = entry
                    stats["live_sessions"] += 1
                    stats["broken_journal_chains"] += 1
                    findings.append({
                        "kind": "broken_journal_chain",
                        "source_key": source.key,
                        "session_id": name,
                        "path": str(entry),
                        "action": None,
                        "details": {
                            "storage_kind": "live",
                            "present_segments": [sn for _, sn in sorted(rotated_segs)],
                            "missing_head": sessions.EVENTS_MEMBER,
                            "missing_predecessor": None,
                            "invalid_predecessor": None,
                            "limit_exceeded": dir_budget_exceeded,
                            "unverified_entry_budget_exceeded": dir_budget_exceeded,
                        },
                    })
                elif dir_budget_exceeded:
                    findings.append({
                        "kind": "unverified_live_dir",
                        "source_key": source.key,
                        "session_id": name,
                        "path": str(entry),
                        "action": None,
                        "details": {
                            "reason": "entry_budget_exceeded",
                            "entry_budget": _MAX_TREE_FILES,
                        },
                    })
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

    archives_by_key: dict[str, list[tuple[str, Path]]] = {}
    sidecars_found: list[tuple[str, str, Path]] = []
    sidecars_by_key: dict[str, dict[str, Path]] = {}
    if archived_root is not None:
        for entry in sorted(archived_root.iterdir(), key=lambda p: p.name):
            info = entry.lstat()
            if is_link_or_reparse(entry, info.st_mode):
                raise SourceLayoutError(f"linked entry in archived store: {entry}")
            stem = sessions.archive_stem(entry)
            parsed = (
                _parse_sidecar_filename(entry.name, case_insensitive=arc_ci)
                if stem is None
                else None
            )
            if not stat.S_ISREG(info.st_mode):
                if stem is not None or parsed is not None:
                    raise SourceLayoutError(f"session observation is not regular: {entry}")
                continue
            if stem is not None:
                archives_by_key.setdefault(_arc_key(stem), []).append((stem, entry))
            elif parsed is not None:
                sidecars_found.append((parsed[0], parsed[1], entry))
                sidecars_by_key.setdefault(_arc_key(parsed[0]), {})[parsed[1]] = entry

    stats["archived_sessions"] = len(archives_by_key)

    # All orphan sidecars are reported read-only (never auto-deleted without a
    # verified surviving copy, since origin.json/workspace.yaml/annotations may
    # be the last surviving attribution or evidence).
    for sid, member, sc_path in sidecars_found:
        if _arc_key(sid) in archives_by_key:
            continue
        kind = (
            "orphan_archive_sidecar"
            if member in ("workspace.yaml", "origin.json")
            else "orphan_evidence_sidecar"
        )
        findings.append({
            "kind": kind,
            "source_key": source.key,
            "session_id": sid,
            "path": str(sc_path),
            "action": None,
            "details": {"member": member, "preserved": True},
        })

    for group_key, arc_items in sorted(archives_by_key.items()):
        sid = arc_items[0][0]
        arc_paths = [p for _, p in arc_items]
        group_sidecars = sidecars_by_key.get(group_key, {})
        logical_digests_map: dict[Path, dict[str, ArchiveMemberDigest]] = {}
        wrapped_paths: dict[Path, str] = {}
        read_errors = 0

        arc_stamps_map: dict[Path, FileStamp] = {}
        for arc_path in arc_paths:
            st = _file_stamp(arc_path)
            if st is not None:
                arc_stamps_map[arc_path] = st

        wrapped_candidates: list[tuple[Path, str, int, bool, str | None]] = []

        for arc_sid, arc_path in arc_items:
            try:
                sessions._validate_session_id(arc_sid)
                codec = sessions.codec_for_archive(arc_path)
                digests, wrap_prefix, chain = audit_archive_single_pass(arc_path, arc_sid)
                if wrap_prefix:
                    logical = {
                        k[len(wrap_prefix) :]: v
                        for k, v in digests.items()
                        if k.startswith(wrap_prefix)
                    }
                    if sessions.EVENTS_MEMBER not in logical:
                        rot_present = sorted(
                            (
                                (n, nm)
                                for nm in logical
                                if "/" not in nm and (n := segment_number(nm)) is not None
                            ),
                            key=lambda pair: pair[0],
                        )
                        if rot_present:
                            read_errors += 1
                            stats["broken_journal_chains"] += 1
                            findings.append({
                                "kind": "broken_journal_chain",
                                "source_key": source.key,
                                "session_id": sid,
                                "path": str(arc_path),
                                "action": None,
                                "details": {
                                    "storage_kind": "archive",
                                    "wrapped": True,
                                    "present_segments": [nm for _, nm in rot_present],
                                    "missing_head": sessions.EVENTS_MEMBER,
                                    "missing_predecessor": None,
                                    "invalid_predecessor": None,
                                    "limit_exceeded": False,
                                },
                            })
                            continue
                        raise ValueError(f"session archive lacks {sessions.EVENTS_MEMBER}")
                    wrapped_paths[arc_path] = wrap_prefix
                    logical_digests_map[arc_path] = logical
                    arc_stamp = arc_stamps_map.get(arc_path) or _file_stamp(arc_path)
                    arc_settled = (
                        arc_stamp is not None and arc_stamp[3] <= (now_ns - min_settle_ns)
                    )
                    can_repack = (
                        arc_settled and writers_quiesced and not has_active_replacement
                    )
                    repack_reason = (
                        "pending_replacement_recovery"
                        if has_active_replacement
                        else "recently_modified"
                        if not arc_settled
                        else ("writers_not_quiesced" if not writers_quiesced else None)
                    )
                    wrapped_candidates.append(
                        (arc_path, codec.name, len(logical), can_repack, repack_reason)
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
                    prefix_cand = f"{arc_sid}/"
                    all_wrapped = bool(digests) and all(
                        k.startswith(prefix_cand) and len(k) > len(prefix_cand) for k in digests
                    )
                    logical_names = (
                        [k[len(prefix_cand) :] for k in digests]
                        if all_wrapped
                        else list(digests)
                    )
                    rot_present = sorted(
                        (
                            (n, nm)
                            for nm in logical_names
                            if "/" not in nm and (n := segment_number(nm)) is not None
                        ),
                        key=lambda pair: pair[0],
                    )
                    if rot_present:
                        read_errors += 1
                        stats["broken_journal_chains"] += 1
                        findings.append({
                            "kind": "broken_journal_chain",
                            "source_key": source.key,
                            "session_id": sid,
                            "path": str(arc_path),
                            "action": None,
                            "details": {
                                "storage_kind": "archive",
                                "wrapped": all_wrapped,
                                "present_segments": [nm for _, nm in rot_present],
                                "missing_head": sessions.EVENTS_MEMBER,
                                "missing_predecessor": None,
                                "invalid_predecessor": None,
                                "limit_exceeded": False,
                            },
                        })
                        continue
                    raise ValueError(f"session archive lacks {sessions.EVENTS_MEMBER}")
                logical_digests_map[arc_path] = digests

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
                OSError,
                ValueError,
                RecursionError,
                NotImplementedError,
                tarfile.TarError,
                zipfile.BadZipFile,
                zlib.error,
                EOFError,
            ) as exc:
                read_errors += 1
                source_errors.append(f"{source.key}/{arc_sid} ({arc_path.name}): {exc}")
                findings.append({
                    "kind": "archive_read_error",
                    "source_key": source.key,
                    "session_id": arc_sid,
                    "path": str(arc_path),
                    "action": None,
                    "details": {"error": str(exc)},
                })

        ordered_logical = list(logical_digests_map.items())
        all_logical_agree = (
            read_errors == 0
            and len(ordered_logical) == len(arc_paths)
            and bool(ordered_logical)
            and all(d == ordered_logical[0][1] for _, d in ordered_logical[1:])
        )
        all_canonical_agree = all_logical_agree and not wrapped_paths

        # Gate actionable wrapped repacks on all_logical_agree so conflicting
        # same-ID archive sets are reported read-only instead of planned.
        for arc_path, codec_name, mem_count, can_repack, repack_reason in wrapped_candidates:
            wrap_finding: dict[str, Any] = {
                "kind": "wrapped_archive",
                "source_key": source.key,
                "session_id": sid,
                "path": str(arc_path),
                "action": "repack_wrapped_archive" if all_logical_agree else None,
                "settled": can_repack if all_logical_agree else False,
                "settle_reason": (
                    repack_reason if all_logical_agree else "archive_set_disagrees_or_unreadable"
                ),
                "details": {
                    "codec": codec_name,
                    "member_count": mem_count,
                    "blocked_by_conflict": not all_logical_agree,
                },
            }
            if include_stamps and all_logical_agree:
                wrap_finding["audit_stamps"] = {
                    "archives": serialize_stamps(arc_stamps_map),
                }
            findings.append(wrap_finding)

        if len(arc_paths) > 1:
            divergent = len(ordered_logical) > 1 and any(
                d != ordered_logical[0][1] for _, d in ordered_logical[1:]
            )
            overlap_kind = (
                "same_store_format_overlap_divergent"
                if divergent
                else "same_store_format_overlap_unverified"
                if read_errors > 0 or len(ordered_logical) < len(arc_paths)
                else "same_store_format_overlap_identical"
            )
            findings.append({
                "kind": overlap_kind,
                "source_key": source.key,
                "session_id": sid,
                "path": str(archived_root),
                "action": None,
                "details": {"archives": [p.name for p in arc_paths]},
            })

        # Report missing sidecars across any readable archive, but offer repair
        # ONLY when every representation for this ID is canonical and identical.
        if ordered_logical and archived_root is not None:
            primary_arc = ordered_logical[0][0]
            missing_sc = [
                m
                for m in EXTRACTABLE_SIDECARS
                if any(m in d for _, d in ordered_logical)
                and m not in group_sidecars
            ]
            if missing_sc:
                all_arcs_settled = all(
                    st[3] <= (now_ns - min_settle_ns) for st in arc_stamps_map.values()
                ) and len(arc_stamps_map) == len(arc_paths)
                if all_canonical_agree:
                    can_repair = (
                        all_arcs_settled and writers_quiesced and not has_active_replacement
                    )
                    repair_reason = (
                        "pending_replacement_recovery"
                        if has_active_replacement
                        else "recently_modified"
                        if not all_arcs_settled
                        else ("writers_not_quiesced" if not writers_quiesced else None)
                    )
                    repair_action: str | None = "extract_missing_sidecars"
                else:
                    can_repair = False
                    repair_reason = (
                        "archive_requires_repack_first"
                        if (all_logical_agree and wrapped_paths)
                        else "archive_set_disagrees_or_unreadable"
                    )
                    repair_action = None
                sc_finding: dict[str, Any] = {
                    "kind": "missing_archive_sidecar",
                    "source_key": source.key,
                    "session_id": sid,
                    "path": str(primary_arc),
                    "action": repair_action,
                    "settled": can_repair,
                    "settle_reason": repair_reason,
                    "details": {
                        "missing_members": missing_sc,
                        "verified_archive_count": len(ordered_logical),
                        "blocked_by_conflict": not all_logical_agree,
                    },
                }
                if include_stamps and repair_action is not None:
                    sc_finding["audit_stamps"] = {
                        "archives": serialize_stamps(arc_stamps_map),
                    }
                findings.append(sc_finding)

        live_match_key = next(
            (
                _cross_key(arc_sid)
                for arc_sid, _ in arc_items
                if _cross_key(arc_sid) in live_sessions
            ),
            None,
        )
        if live_match_key is not None and arc_paths and archived_root is not None:
            stats["overlaps"] += 1
            live_dir = live_sessions[live_match_key]
            if not all_logical_agree:
                findings.append({
                    "kind": "live_archive_overlap_divergent",
                    "source_key": source.key,
                    "session_id": sid,
                    "path": str(live_dir),
                    "action": None,
                    "details": {
                        "reason": "archive_set_unreadable_or_divergent",
                        "archives": [p.name for p in arc_paths],
                    },
                })
                continue

            primary_arc, arc_digests = ordered_logical[0]
            sidecars_ok, sc_mismatches, sc_stamps = _sidecars_agree_with_archive(
                archived_root, sid, arc_digests, sidecar_paths=group_sidecars
            )
            if not sidecars_ok:
                findings.append({
                    "kind": "live_archive_overlap_divergent",
                    "source_key": source.key,
                    "session_id": sid,
                    "path": str(live_dir),
                    "action": None,
                    "details": {
                        "archive_path": str(primary_arc),
                        "reason": "archive_sidecar_disagreement",
                        "mismatched_sidecars": sc_mismatches,
                    },
                })
                continue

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

            extra_in_live, extra_in_archive, mismatched, live_file_count = (
                _compare_live_to_archive(
                    live_dir, stamps, arc_digests, ignore_stale_locks=ignore_stale_locks
                )
            )
            if (
                not extra_in_live
                and not extra_in_archive
                and not mismatched
                and sessions.EVENTS_MEMBER in stamps
            ):
                # Only canonical archives permit live retirement; wrapped
                # archives still classify accurately as identical overlaps.
                if wrapped_paths:
                    findings.append({
                        "kind": "live_archive_overlap_identical",
                        "source_key": source.key,
                        "session_id": sid,
                        "path": str(live_dir),
                        "action": None,
                        "settled": False,
                        "settle_reason": "archive_requires_repack_first",
                        "details": {
                            "archive_path": str(primary_arc),
                            "verified_archive_count": len(ordered_logical),
                            "live_file_count": live_file_count,
                        },
                    })
                else:
                    try:
                        require_disposable_tree(live_dir)
                        disposable_live = True
                    except (WorktreeStatePreservationError, OSError, ValueError):
                        disposable_live = False
                    if not disposable_live:
                        findings.append({
                            "kind": "live_archive_overlap_identical",
                            "source_key": source.key,
                            "session_id": sid,
                            "path": str(live_dir),
                            "action": None,
                            "settled": False,
                            "settle_reason": "worktree_state_protected",
                            "details": {
                                "archive_path": str(primary_arc),
                                "verified_archive_count": len(ordered_logical),
                                "live_file_count": live_file_count,
                                "lock_files": locks,
                            },
                        })
                        continue
                    cutoff_ns = now_ns - min_settle_ns
                    arcs_settled = len(arc_stamps_map) == len(arc_paths) and all(
                        st[3] <= cutoff_ns for st in arc_stamps_map.values()
                    )
                    sidecars_settled = all(
                        st[3] <= cutoff_ns for st in sc_stamps.values()
                    )
                    all_settled = (
                        settled
                        and arcs_settled
                        and sidecars_settled
                        and not has_active_replacement
                    )
                    can_retire = all_settled and writers_quiesced
                    effective_reason = (
                        "pending_replacement_recovery"
                        if has_active_replacement
                        else settle_reason
                        if not settled
                        else "recently_modified_archive"
                        if not arcs_settled
                        else "recently_modified_sidecar"
                        if not sidecars_settled
                        else ("writers_not_quiesced" if not writers_quiesced else None)
                    )
                    retire_finding: dict[str, Any] = {
                        "kind": "live_archive_overlap_identical",
                        "source_key": source.key,
                        "session_id": sid,
                        "path": str(live_dir),
                        "action": "retire_identical_live_overlap",
                        "settled": can_retire,
                        "settle_reason": effective_reason,
                        "details": {
                            "archive_path": str(primary_arc),
                            "verified_archive_count": len(ordered_logical),
                            "live_file_count": live_file_count,
                            "lock_files": locks,
                        },
                    }
                    if include_stamps:
                        retire_finding["audit_stamps"] = {
                            "live": serialize_stamps(stamps),
                            "archives": serialize_stamps(arc_stamps_map),
                            "sidecars": serialize_stamps(sc_stamps),
                        }
                    findings.append(retire_finding)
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
                        "extra_in_archive": extra_in_archive[:20],
                        "mismatched": mismatched[:20],
                    },
                })

    return stats, findings, source_errors


def _resolve_single_source(resolved: Path, source_filter: str) -> ArchiveSource | None:
    """Resolve one validated *source_filter* directly without scanning sibling groups."""
    from agent_logger.source_roots import LayoutKind, _source, validate_source_key
    from agent_logger.sync.worktree_state_namespace import is_namespace_directory

    key = validate_source_key(source_filter)
    parts = key.split("/")
    if len(parts) == 1:
        layout: LayoutKind = "flat"
        target = resolved / parts[0]
        if not target.exists():
            return None
        if is_namespace_directory(resolved, parts[0]):
            return None
        return _source(resolved, target, layout)

    group_name, leaf_name = parts
    group_dir = resolved / group_name
    if not group_dir.exists():
        return None
    if existing_real_directory(group_dir) is None:
        raise SourceLayoutError(f"unsafe or linked provider group: {group_dir}")
    if is_namespace_directory(resolved, group_name):
        return None
    target = group_dir / leaf_name
    if not target.exists():
        return None
    if is_namespace_directory(group_dir, leaf_name):
        return None
    layout = "container" if group_name.endswith(".containers") else "codespace"
    return _source(resolved, target, layout)


def audit_corpus(
    root: Path,
    *,
    source_filter: str | None = None,
    min_settle_hours: float = DEFAULT_MIN_SETTLE_HOURS,
    ignore_stale_locks: bool = False,
    writers_quiesced: bool = False,
    now_epoch: float | None = None,
    include_stamps: bool = False,
) -> dict[str, Any]:
    """Perform a strictly read-only audit of a multi-source session corpus."""
    min_settle_ns = validate_min_settle_hours(min_settle_hours)
    resolved = root.expanduser().resolve()
    now_ns = int((now_epoch if now_epoch is not None else time.time()) * 1_000_000_000)

    sources_out: list[dict[str, Any]] = []
    all_findings: list[dict[str, Any]] = []
    errors: list[str] = []

    def _on_error(key: str, exc: OSError | ValueError) -> None:
        if source_filter and key != source_filter and not source_filter.startswith(f"{key}/"):
            return
        errors.append(f"{key}: {exc}")
        all_findings.append({
            "kind": "source_error",
            "source_key": key,
            "session_id": None,
            "path": str(resolved / key),
            "action": None,
            "details": {"error": str(exc)},
        })

    if source_filter is not None:
        if existing_real_directory(resolved) is None:
            raise SourceLayoutError(f"missing or unsafe archive directory: {resolved}")
        selected_sources: list[ArchiveSource] = []
        try:
            one = _resolve_single_source(resolved, source_filter)
            if one is not None:
                selected_sources.append(one)
            else:
                _on_error(
                    source_filter,
                    SourceLayoutError(
                        f"archive source not found or not auditable: {source_filter}"
                    ),
                )
        except (OSError, ValueError) as exc:
            _on_error(source_filter, exc)
    else:
        if existing_real_directory(resolved) is None:
            raise SourceLayoutError(f"missing or unsafe archive directory: {resolved}")
        selected_sources = []
        try:
            for src in iter_archive_sources(resolved, on_error=_on_error):
                selected_sources.append(src)
        except (OSError, ValueError) as exc:
            _on_error(resolved.name, exc)

    for source in selected_sources:
        try:
            stats, s_findings, s_errors = _audit_source(
                source,
                now_ns=now_ns,
                min_settle_ns=min_settle_ns,
                ignore_stale_locks=ignore_stale_locks,
                writers_quiesced=writers_quiesced,
                include_stamps=include_stamps,
            )
        except (OSError, ValueError) as exc:
            _on_error(source.key, exc)
            continue
        sources_out.append(stats)
        all_findings.extend(s_findings)
        errors.extend(s_errors)

    counts_by_kind = dict(sorted(Counter(f["kind"] for f in all_findings).items()))
    counts_by_action = dict(
        sorted(
            Counter(
                f["action"] for f in all_findings if f.get("action") and f.get("settled")
            ).items()
        )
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
