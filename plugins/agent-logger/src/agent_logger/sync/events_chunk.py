"""Offline bounded-chunk splitting for oversized ``events.jsonl`` logs.

Splits an idle session's monolithic ``events.jsonl`` into bounded archived
segments (``events.1.jsonl`` .. ``events.N.jsonl``, each ``<= max_chunk_bytes``)
chained with ``session.journal_link`` records, plus a compact standalone head
``events.jsonl`` retaining root session state and the active context window.

Both passes run in bounded memory (Pass 1 keeps only latest per-key root state
and active-tail references; Pass 2 streams the head replay directly to disk).
Mutations hold runtime-compatible exclusive session ownership through final
validation, publication, and verification, and write a verified ZIP backup of
the untouched ``events.jsonl`` outside ``session-state/`` before mutating.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_logger import journal_chain
from agent_logger.sync.events_chunk_backup import (
    DEFAULT_BACKUP_SUBDIR,
    BackupError,
    BackupInfo,
    RestoreResult,
    SessionOwnershipError,
    acquire_session_ownership,
    create_events_backup,
    is_plain_directory,
    open_private_binary,
    resolve_backup_root,
    restore_events_backup,
    validate_session_backup_dir,
    validate_session_id,
)
from agent_logger.sync.events_chunk_schema import (
    FALLBACK_ACCOUNTING_TYPES,
    HEAD_REPLAY_NOISE_TYPES,
    LATEST_STATE_TYPES,
    extract_event_id,
    is_checkpoint_eligible_event,
    make_journal_link_line,
    mark_checkpoint,
    parse_existing_prefix,
    read_last_event_id,
    resolve_prior_chunk_anchors,
    scan_fallback_tail_metadata,
    skill_content_id,
    utc_now_iso,
)
from agent_logger.sync.events_prune import (
    _event_is_child_owned,
    _is_applied_compaction,
    session_is_idle,
)
from agent_logger.sync.events_rotate import session_in_use
from agent_logger.sync.provenance import durable_replace

__all__ = [
    "DEFAULT_BACKUP_SUBDIR",
    "DEFAULT_FALLBACK_TAIL_BYTES",
    "DEFAULT_MAX_CHUNK_BYTES",
    "DEFAULT_MIN_IDLE_SECONDS",
    "DEFAULT_THRESHOLD_BYTES",
    "BackupError",
    "BackupInfo",
    "ChunkResult",
    "ChunkSummary",
    "RestoreResult",
    "SegmentInfo",
    "chunk_inactive_sessions",
    "chunk_session",
    "create_events_backup",
    "resolve_backup_root",
    "restore_events_backup",
    "validate_session_id",
]

DEFAULT_THRESHOLD_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_CHUNK_BYTES = 100 * 1024 * 1024
DEFAULT_FALLBACK_TAIL_BYTES = 16 * 1024 * 1024
DEFAULT_MIN_IDLE_SECONDS = 1800.0

_COPY_CHUNK_BYTES = 1024 * 1024
_ASSET_ID_RE = re.compile(rb'"assetId"\s*:\s*"([^"]+)"')


@dataclass
class SegmentInfo:
    name: str
    bytes: int
    original_lines: int
    total_lines: int
    previous_file: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "bytes": self.bytes,
            "original_lines": self.original_lines,
            "total_lines": self.total_lines,
            "previous_file": self.previous_file,
        }


@dataclass
class ChunkResult:
    session_id: str
    events_path: str
    original_bytes: int
    status: str
    reason: str = ""
    final_bytes: int | None = None
    original_history_lines: int = 0
    new_head_lines: int = 0
    anchored_skill_bodies: int = 0
    anchored_binary_assets: int = 0
    dropped_unknown_in_head: int = 0
    boundary_type: str = ""
    boundary_line: int = 0
    segments: list[SegmentInfo] = field(default_factory=list)
    backup: BackupInfo | None = None
    verified_conservation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "events_path": self.events_path,
            "original_bytes": self.original_bytes,
            "final_bytes": self.final_bytes,
            "status": self.status,
            "reason": self.reason,
            "original_history_lines": self.original_history_lines,
            "new_head_lines": self.new_head_lines,
            "anchored_skill_bodies": self.anchored_skill_bodies,
            "anchored_binary_assets": self.anchored_binary_assets,
            "dropped_unknown_in_head": self.dropped_unknown_in_head,
            "boundary_type": self.boundary_type,
            "boundary_line": self.boundary_line,
            "segments": [s.to_dict() for s in self.segments],
            "backup": self.backup.to_dict() if self.backup is not None else None,
            "verified_conservation": self.verified_conservation,
        }


@dataclass
class ChunkSummary:
    threshold_bytes: int
    max_chunk_bytes: int
    dry_run: bool
    backup_root: str | None = None
    scanned: int = 0
    skipped_small: int = 0
    skipped_active: int = 0
    candidates: int = 0
    chunked: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    backup_bytes: int = 0
    failed: list[str] = field(default_factory=list)
    results: list[ChunkResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "threshold_bytes": self.threshold_bytes,
            "max_chunk_bytes": self.max_chunk_bytes,
            "dry_run": self.dry_run,
            "backup_root": self.backup_root,
            "scanned": self.scanned,
            "skipped_small": self.skipped_small,
            "skipped_active": self.skipped_active,
            "candidates": self.candidates,
            "chunked": self.chunked,
            "bytes_before": self.bytes_before,
            "bytes_after": self.bytes_after,
            "backup_bytes": self.backup_bytes,
            "failed": self.failed,
            "results": [r.to_dict() for r in self.results],
        }


def chunk_session(
    session_dir: Path,
    *,
    threshold_bytes: int = DEFAULT_THRESHOLD_BYTES,
    max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
    min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS,
    fallback_tail_bytes: int = DEFAULT_FALLBACK_TAIL_BYTES,
    drop_noise_in_head: bool = True,
    backup_root: Path | None = None,
    excluded_backup_roots: tuple[Path, ...] = (),
    dry_run: bool = False,
    verify: bool = True,
) -> ChunkResult:
    """Split one idle session's ``events.jsonl`` into bounded segments + compact head."""
    raw_session_dir = session_dir.expanduser()
    session_id = raw_session_dir.name
    events_path_hint = raw_session_dir / journal_chain.HEAD_SEGMENT

    if not is_plain_directory(raw_session_dir):
        return ChunkResult(session_id, str(events_path_hint), 0, "skipped", "not-plain-directory")

    resolved_dir = raw_session_dir.resolve()
    events_path = resolved_dir / journal_chain.HEAD_SEGMENT

    if not events_path.exists():
        return ChunkResult(session_id, str(events_path), 0, "skipped", "missing")
    if not journal_chain.is_plain_segment(events_path):
        return ChunkResult(session_id, str(events_path), 0, "skipped", "not-regular-file")

    try:
        st = events_path.stat()
    except OSError as exc:
        return ChunkResult(session_id, str(events_path), 0, "failed", str(exc))

    size = st.st_size
    if size < threshold_bytes:
        return ChunkResult(session_id, str(events_path), size, "skipped", "below-threshold")

    in_use = session_in_use(resolved_dir)
    if in_use:
        return ChunkResult(session_id, str(events_path), size, "skipped", in_use)

    if not session_is_idle(events_path, min_idle_seconds=min_idle_seconds):
        return ChunkResult(session_id, str(events_path), size, "skipped", "recently-written")

    result = ChunkResult(
        session_id=session_id,
        events_path=str(events_path),
        original_bytes=size,
        status="failed",
    )

    try:
        prev_seg_name, prefix_lines = parse_existing_prefix(events_path)
        base_seg_num = journal_chain.segment_number(prev_seg_name) if prev_seg_name else 0
        assert base_seg_num is not None
        if prev_seg_name is not None:
            prev_seg_path = resolved_dir / prev_seg_name
            if not prev_seg_path.exists() or not journal_chain.is_plain_segment(prev_seg_path):
                result.reason = f"existing predecessor segment missing or invalid: {prev_seg_name}"
                return result

        existing_nums = [
            num
            for p in resolved_dir.iterdir()
            if (num := journal_chain.segment_number(p.name)) is not None
        ]
    except OSError as exc:
        result.reason = str(exc)
        return result
    max_existing = max(existing_nums) if existing_nums else 0
    if max_existing > base_seg_num:
        result.reason = (
            f"higher-numbered segment events.{max_existing}.jsonl exists beyond head link {prev_seg_name}"
        )
        return result

    # ------------------------------------------------------------------
    # Pass 1: bounded-memory streaming scan + exact sequential packing check
    # ------------------------------------------------------------------
    new_history_lines = 0
    new_history_bytes = 0

    session_start_idx: int | None = None
    session_start_raw: bytes | None = None
    seg_checkpoint_start_bytes: bytes | None = None
    link_ts = utc_now_iso()
    probe_link_len = len(
        make_journal_link_line(
            session_id=session_id,
            previous_file=f"events.{max(1, base_seg_num + 999)}.jsonl",
            parent_id="00000000-0000-4000-8000-000000000000",
            timestamp=link_ts,
        )
    )

    # Sequential packing simulation for exact per-segment overflow validation
    sim_seg_num = base_seg_num + 1
    sim_seg_bytes = 0
    sim_seg_lines = 0
    packing_error: str | None = None

    last_boundary_idx: int | None = None
    last_boundary_type = ""

    # Bounded state dicts (O(distinct state keys), never history-wide lists!)
    current_state: dict[tuple[str, str | None], int] = {}
    current_accounting: dict[str, int] = {}
    current_schedules: dict[str, int] = {}
    boundary_state: dict[tuple[str, str | None], int] = {}
    boundary_accounting: dict[str, int] = {}
    boundary_schedules: dict[str, int] = {}
    tail_has_accounting: set[str] = set()

    # Bounded deque of root user.message positions within fallback_tail_bytes
    # (only maintained while last_boundary_idx is None).
    fallback_turns: deque[tuple[int, int]] = deque()

    # Skill body / binary asset first-definition indices (O(distinct unique skills/assets))
    # and active-tail references since last_boundary_idx (reset at each boundary).
    skill_body_defs: dict[str, int] = {}
    tail_skill_refs: set[str] = set()
    binary_asset_defs: dict[str, int] = {}
    tail_asset_refs: set[str] = set()

    cum_bytes = 0
    last_raw_ends_newline = True
    try:
        fh_pass1 = open(events_path, "rb")
    except OSError as exc:
        result.reason = str(exc)
        return result
    with fh_pass1 as fh:
        for idx, raw in enumerate(fh):
            last_raw_ends_newline = raw.endswith(b"\n")
            raw_len = len(raw)

            if idx == 0 and prev_seg_name is not None:
                cum_bytes += raw_len
                continue

            if last_boundary_idx is not None and b'"assetId"' in raw and b'"session.binary_asset"' not in raw:
                for m in _ASSET_ID_RE.finditer(raw):
                    tail_asset_refs.add(m.group(1).decode("utf-8", errors="ignore"))

            parsed: dict[str, Any] | None = None
            if (
                b'"session.' in raw
                or b'"system.message"' in raw
                or b'"instruction.update"' in raw
                or b'"user.message"' in raw
                or b'"skill.' in raw
            ):
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict):
                        parsed = obj
                except ValueError:
                    parsed = None

            if parsed is not None:
                t = parsed.get("type")
                raw_data = parsed.get("data")
                data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                is_child = _event_is_child_owned(parsed)

                if t == "session.start" and not is_child and session_start_idx is None:
                    session_start_idx = idx
                    session_start_raw = raw
                    seg_checkpoint_start_bytes = mark_checkpoint(raw)
                elif t == "session.context_cleared" and not is_child:
                    last_boundary_idx = idx
                    last_boundary_type = "session.context_cleared"
                    boundary_state = dict(current_state)
                    boundary_accounting = dict(current_accounting)
                    boundary_schedules = dict(current_schedules)
                    tail_has_accounting.clear()
                    tail_skill_refs.clear()
                    tail_asset_refs.clear()
                    fallback_turns.clear()
                elif t == "session.compaction_complete" and not is_child:
                    if _is_applied_compaction(parsed):
                        last_boundary_idx = idx
                        last_boundary_type = "session.compaction_complete"
                        boundary_state = dict(current_state)
                        boundary_accounting = dict(current_accounting)
                        boundary_schedules = dict(current_schedules)
                        tail_has_accounting.clear()
                        tail_skill_refs.clear()
                        tail_asset_refs.clear()
                        fallback_turns.clear()
                elif t == "instruction.update" and not is_child:
                    iname = data.get("name")
                    current_state[(t, iname if isinstance(iname, str) else None)] = idx
                elif t == "system.message" and not is_child:
                    role = data.get("role")
                    sname = data.get("name")
                    current_state[(t, f"{role or 'system'}:{sname or ''}")] = idx
                elif t in LATEST_STATE_TYPES and not is_child:
                    current_state[(t, None)] = idx
                elif t in FALLBACK_ACCOUNTING_TYPES and not is_child:
                    current_accounting[t] = idx
                    if last_boundary_idx is not None:
                        tail_has_accounting.add(t)
                elif (
                    t
                    in (
                        "session.schedule_created",
                        "session.schedule_cancelled",
                        "session.schedule_rearmed",
                    )
                    and not is_child
                ):
                    sched_key = str(data.get("scheduleId") or data.get("id") or idx)
                    if t == "session.schedule_cancelled":
                        current_schedules.pop(sched_key, None)
                    else:
                        current_schedules[sched_key] = idx
                elif t == "user.message" and not is_child and last_boundary_idx is None:
                    fallback_turns.append((idx, cum_bytes))
                    cutoff_off = cum_bytes - fallback_tail_bytes
                    while fallback_turns and fallback_turns[0][1] < cutoff_off:
                        fallback_turns.popleft()
                elif t in ("skill.invoked", "skill.context_delivered"):
                    content = data.get("content")
                    if isinstance(content, str):
                        cid = skill_content_id(content)
                        if cid not in skill_body_defs:
                            skill_body_defs[cid] = idx
                elif t in ("skill.invoked_ref", "skill.context_delivered_ref"):
                    if last_boundary_idx is not None:
                        ref_cid = data.get("contentId")
                        if isinstance(ref_cid, str):
                            tail_skill_refs.add(ref_cid)
                elif t == "session.binary_asset":
                    aid = data.get("assetId")
                    if isinstance(aid, str) and aid not in binary_asset_defs:
                        binary_asset_defs[aid] = idx

            if idx >= prefix_lines:
                new_history_lines += 1
                new_history_bytes += raw_len
                if packing_error is None:
                    seg_overhead = (
                        (probe_link_len + len(seg_checkpoint_start_bytes))
                        if (sim_seg_num >= 2 and seg_checkpoint_start_bytes is not None)
                        else 0
                    )
                    if sim_seg_lines == 0:
                        sim_seg_bytes = seg_overhead
                    elif (sim_seg_bytes + raw_len) > max_chunk_bytes:
                        sim_seg_num += 1
                        seg_overhead = (
                            (probe_link_len + len(seg_checkpoint_start_bytes))
                            if seg_checkpoint_start_bytes is not None
                            else 0
                        )
                        sim_seg_bytes = seg_overhead
                        sim_seg_lines = 0
                    if (sim_seg_bytes + raw_len) > max_chunk_bytes:
                        if sim_seg_num >= 2 and raw_len <= max_chunk_bytes:
                            packing_error = (
                                f"record ({raw_len} bytes) plus segment framing "
                                f"({sim_seg_bytes} bytes) exceeds max_chunk_bytes ({max_chunk_bytes})"
                            )
                        else:
                            packing_error = (
                                f"record size ({raw_len} bytes) exceeds "
                                f"max_chunk_bytes ({max_chunk_bytes})"
                            )
                    else:
                        sim_seg_bytes += raw_len
                        sim_seg_lines += 1

            cum_bytes += raw_len

    result.original_history_lines = new_history_lines
    if new_history_lines == 0:
        result.status = "skipped"
        result.reason = "no-new-history"
        return result

    if not last_raw_ends_newline:
        result.reason = "incomplete trailing record (missing newline)"
        return result

    if session_start_raw is None or seg_checkpoint_start_bytes is None:
        result.reason = "session.start not found in events.jsonl"
        return result

    if packing_error is not None:
        result.reason = packing_error
        return result

    selected_header_indices: set[int] = set()
    if last_boundary_idx is not None:
        boundary_idx = last_boundary_idx
        boundary_type = last_boundary_type
        if session_start_idx is not None and session_start_idx < boundary_idx:
            selected_header_indices.add(session_start_idx)
        selected_header_indices.update(boundary_state.values())
        for acc_type, acc_idx in boundary_accounting.items():
            if acc_type not in tail_has_accounting:
                selected_header_indices.add(acc_idx)
        selected_header_indices.update(boundary_schedules.values())
    else:
        target_offset = max(0, cum_bytes - fallback_tail_bytes)
        found_boundary: tuple[int, int] | None = None
        for tidx, toff in fallback_turns:
            if toff >= target_offset:
                found_boundary = (tidx, toff)
                break
        if found_boundary is None:
            result.status = "skipped"
            result.reason = "no-tail-boundary-within-budget"
            return result
        boundary_idx, _ = found_boundary
        boundary_type = "fallback_tail_bytes"
        (
            fb_state,
            fb_accounting,
            fb_tail_acc,
            tail_skill_refs,
            tail_asset_refs,
            fb_sched,
        ) = scan_fallback_tail_metadata(events_path, boundary_idx, prefix_lines)
        if session_start_idx is not None and session_start_idx < boundary_idx:
            selected_header_indices.add(session_start_idx)
        selected_header_indices.update(fb_state.values())
        for acc_type, acc_idx in fb_accounting.items():
            if acc_type not in fb_tail_acc:
                selected_header_indices.add(acc_idx)
        selected_header_indices.update(fb_sched)

    result.boundary_type = boundary_type
    result.boundary_line = boundary_idx

    anchored_skills = 0
    missing_skills: set[str] = set()
    for cid in tail_skill_refs:
        def_idx = skill_body_defs.get(cid)
        if def_idx is not None and def_idx < boundary_idx:
            if def_idx not in selected_header_indices:
                selected_header_indices.add(def_idx)
                anchored_skills += 1
        elif def_idx is None:
            missing_skills.add(cid)

    anchored_assets = 0
    missing_assets: set[str] = set()
    for aid in tail_asset_refs:
        def_idx = binary_asset_defs.get(aid)
        if def_idx is not None and def_idx < boundary_idx:
            if def_idx not in selected_header_indices:
                selected_header_indices.add(def_idx)
                anchored_assets += 1
        elif def_idx is None:
            missing_assets.add(aid)

    # On incremental re-chunking, newly appended tail events can reference skill
    # bodies or binary assets archived in an earlier segment. Resolve them from
    # prior segments (and fail closed if any required reference is still missing).
    prior_anchor_lines: list[bytes] = []
    if missing_skills or missing_assets:
        if prev_seg_name is not None:
            prior_anchor_lines, still_skills, still_assets = resolve_prior_chunk_anchors(
                resolved_dir, missing_skills, missing_assets
            )
            anchored_skills += len(missing_skills) - len(still_skills)
            anchored_assets += len(missing_assets) - len(still_assets)
            missing_skills, missing_assets = still_skills, still_assets
        if missing_skills:
            result.reason = (
                f"unresolved skill content reference(s) in active tail: "
                f"{sorted(missing_skills)[0]}"
            )
            return result
        if missing_assets:
            result.reason = (
                f"unresolved binary asset reference(s) in active tail: "
                f"{sorted(missing_assets)[0]}"
            )
            return result

    result.anchored_skill_bodies = anchored_skills
    result.anchored_binary_assets = anchored_assets

    if dry_run:
        result.status = "dry-run"
        result.reason = (
            f"would archive {new_history_lines} lines ({new_history_bytes / (1024 * 1024):.1f} MiB) "
            f"into <= {max_chunk_bytes / (1024 * 1024):.1f} MiB segments; "
            f"head from {boundary_type}@{boundary_idx}"
        )
        return result

    # Validate backup destination before acquiring ownership or mutating anything.
    if backup_root is not None:
        try:
            validate_session_backup_dir(
                backup_root,
                resolved_dir,
                session_id,
                excluded_roots=excluded_backup_roots,
            )
        except BackupError as exc:
            result.reason = str(exc)
            return result

    # ------------------------------------------------------------------
    # Hold runtime-compatible exclusive session ownership through backup,
    # Pass 2 staging, final validation, atomic publication, and verification.
    # ------------------------------------------------------------------
    tmp_files: list[Path] = []
    moved_segments: list[Path] = []
    committed_segments: list[tuple[Path, Path, SegmentInfo]] = []
    head_published = False
    head_bytes = 0
    prepend_start = False
    dropped_unknown = 0
    head_replay_count = 0
    head_replay_first_type: str | None = None

    current_seg_num = base_seg_num + 1
    prev_file_for_seg: str | None = prev_seg_name
    prev_last_id: str | None = (
        read_last_event_id(resolved_dir / prev_seg_name) if prev_seg_name else None
    )

    seg_fh = None
    head_body_fh = None
    seg_tmp: Path | None = None
    seg_final: Path | None = None
    seg_bytes = 0
    seg_orig_lines = 0
    seg_total_lines = 0
    seg_last_id: str | None = prev_last_id
    last_raw_in_seg: bytes | None = None

    def _open_new_segment() -> None:
        nonlocal seg_fh, seg_tmp, seg_final, seg_bytes, seg_orig_lines, seg_total_lines
        nonlocal last_raw_in_seg
        seg_name = f"events.{current_seg_num}.jsonl"
        seg_final = resolved_dir / seg_name
        seg_tmp = resolved_dir / f".{seg_name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        tmp_files.append(seg_tmp)
        seg_fh = open_private_binary(seg_tmp)
        seg_bytes = 0
        seg_orig_lines = 0
        seg_total_lines = 0
        last_raw_in_seg = None
        if current_seg_num >= 2:
            assert prev_file_for_seg is not None
            assert seg_checkpoint_start_bytes is not None
            link_bytes = make_journal_link_line(
                session_id=session_id,
                previous_file=prev_file_for_seg,
                parent_id=prev_last_id,
                timestamp=link_ts,
            )
            seg_fh.write(link_bytes)
            seg_fh.write(seg_checkpoint_start_bytes)
            seg_bytes += len(link_bytes) + len(seg_checkpoint_start_bytes)
            seg_total_lines += 2

    def _close_current_segment() -> None:
        nonlocal seg_fh, seg_tmp, seg_final, current_seg_num
        nonlocal prev_file_for_seg, prev_last_id, seg_last_id, last_raw_in_seg
        if seg_fh is None:
            return
        seg_fh.flush()
        os.fsync(seg_fh.fileno())
        seg_fh.close()
        assert seg_tmp is not None and seg_final is not None
        extracted = extract_event_id(last_raw_in_seg)
        if extracted:
            seg_last_id = extracted
        info = SegmentInfo(
            name=seg_final.name,
            bytes=seg_bytes,
            original_lines=seg_orig_lines,
            total_lines=seg_total_lines,
            previous_file=prev_file_for_seg if current_seg_num >= 2 else None,
        )
        committed_segments.append((seg_tmp, seg_final, info))
        prev_file_for_seg = seg_final.name
        prev_last_id = seg_last_id
        current_seg_num += 1
        seg_fh = None
        seg_tmp = None
        seg_final = None
        last_raw_in_seg = None

    head_body_tmp = resolved_dir / f".events.head-body.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    tmp_files.append(head_body_tmp)

    try:
        with acquire_session_ownership(resolved_dir):
            # Confirm events.jsonl did not change before acquiring ownership.
            st_owned = events_path.stat()
            if st_owned.st_size != st.st_size or st_owned.st_mtime_ns != st.st_mtime_ns:
                result.reason = "events.jsonl changed before acquiring session ownership"
                return result

            if verify:
                # Capture the full reader-visible history (including existing
                # predecessors) through journal_chain.iter_session_history before
                # mutating, so post-commit verification proves reader parity.
                chain_sha_before = hashlib.sha256()
                chain_lines_before = 0
                for hline in journal_chain.iter_session_history(resolved_dir):
                    chain_sha_before.update(hline.encode("utf-8"))
                    chain_lines_before += 1
            else:
                chain_sha_before = None
                chain_lines_before = 0

            if backup_root is not None:
                try:
                    result.backup = create_events_backup(
                        events_path,
                        backup_root,
                        session_id=session_id,
                        head_previous_file=prev_seg_name,
                        max_chunk_bytes=max_chunk_bytes,
                        excluded_roots=excluded_backup_roots,
                    )
                except (BackupError, OSError) as exc:
                    result.reason = f"backup failed: {exc}"
                    return result

            head_body_fh = open_private_binary(head_body_tmp)
            with open(events_path, "rb") as src:
                for idx, raw in enumerate(src):
                    if idx >= prefix_lines:
                        if seg_fh is None:
                            _open_new_segment()
                        elif seg_orig_lines > 0 and (seg_bytes + len(raw)) > max_chunk_bytes:
                            _close_current_segment()
                            _open_new_segment()
                        if (seg_bytes + len(raw)) > max_chunk_bytes:
                            raise RuntimeError(
                                f"segment {current_seg_num} would exceed max_chunk_bytes "
                                f"({seg_bytes + len(raw)} > {max_chunk_bytes})"
                            )
                        assert seg_fh is not None
                        seg_fh.write(raw)
                        seg_bytes += len(raw)
                        seg_orig_lines += 1
                        seg_total_lines += 1
                        last_raw_in_seg = raw

                    if idx in selected_header_indices or idx >= boundary_idx:
                        try:
                            ev = json.loads(raw)
                        except ValueError:
                            continue
                        if not isinstance(ev, dict):
                            continue
                        t = ev.get("type")
                        if not is_checkpoint_eligible_event(ev, drop_noise=drop_noise_in_head):
                            if t not in HEAD_REPLAY_NOISE_TYPES and t != "session.journal_link":
                                dropped_unknown += 1
                            continue
                        ev["checkpoint"] = True
                        encoded = (
                            json.dumps(ev, separators=(",", ":"), ensure_ascii=False) + "\n"
                        ).encode("utf-8")
                        head_body_fh.write(encoded)
                        if head_replay_count == 0 and isinstance(t, str):
                            head_replay_first_type = t
                        head_replay_count += 1

            _close_current_segment()
            head_body_fh.flush()
            head_body_fh.close()
            head_body_fh = None
            result.dropped_unknown_in_head = dropped_unknown

            if not committed_segments:
                raise RuntimeError("no archived segments produced")
            last_seg_name = committed_segments[-1][2].name
            head_link_bytes = make_journal_link_line(
                session_id=session_id,
                previous_file=last_seg_name,
                parent_id=prev_last_id,
                timestamp=utc_now_iso(),
            )
            prepend_start = head_replay_first_type != "session.start"

            head_tmp = resolved_dir / f".events.jsonl.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            tmp_files.append(head_tmp)
            head_bytes = 0
            with open_private_binary(head_tmp) as hfh, open(head_body_tmp, "rb") as bfh:
                hfh.write(head_link_bytes)
                head_bytes += len(head_link_bytes)
                if prepend_start:
                    hfh.write(seg_checkpoint_start_bytes)
                    head_bytes += len(seg_checkpoint_start_bytes)
                    for anchor_line in prior_anchor_lines:
                        hfh.write(anchor_line)
                        head_bytes += len(anchor_line)
                elif prior_anchor_lines:
                    # Insert prior-chunk anchors right after the leading session.start line
                    # so line 1 stays session.start and anchors precede all tail refs.
                    first_line = bfh.readline()
                    hfh.write(first_line)
                    head_bytes += len(first_line)
                    for anchor_line in prior_anchor_lines:
                        hfh.write(anchor_line)
                        head_bytes += len(anchor_line)
                while True:
                    chunk = bfh.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    hfh.write(chunk)
                    head_bytes += len(chunk)
                hfh.flush()
                os.fsync(hfh.fileno())
            head_body_tmp.unlink(missing_ok=True)

            # Final directory, stat, and open-writer/idleness checks right before swap.
            if not is_plain_directory(raw_session_dir):
                raise RuntimeError("session directory changed or became a link during chunking")
            st_now = events_path.stat()
            if st_now.st_size != st.st_size or st_now.st_mtime_ns != st.st_mtime_ns:
                raise RuntimeError("events.jsonl changed while chunking; aborting commit")
            if not session_is_idle(events_path, min_idle_seconds=min_idle_seconds):
                raise RuntimeError("events.jsonl became active or open for writing before commit")

            for seg_tmp_path, seg_final_path, _ in committed_segments:
                if seg_final_path.exists():
                    raise RuntimeError(
                        f"refusing to overwrite existing segment {seg_final_path.name}"
                    )
                moved_segments.append(seg_final_path)
                durable_replace(seg_tmp_path, seg_final_path)

            # Conservatively mark publication attempted BEFORE durable_replace so
            # even an interrupt arriving immediately after the rename completes
            # never deletes archived segments referenced by the new head. If the
            # rename itself raises OSError and head_tmp still exists, publication
            # did not occur, so clear head_published to let cleanup remove moved_segments.
            head_published = True
            try:
                durable_replace(head_tmp, events_path)
            except OSError:
                if head_tmp.exists():
                    head_published = False
                raise

            result.segments = [info for _, _, info in committed_segments]
            result.final_bytes = head_bytes
            result.new_head_lines = (
                1 + head_replay_count + len(prior_anchor_lines) + (1 if prepend_start else 0)
            )

            # Verify conservation end-to-end through journal_chain.iter_session_history
            # while still holding exclusive session ownership.
            if verify:
                assert chain_sha_before is not None
                chain_sha_after = hashlib.sha256()
                chain_lines_after = 0
                for hline in journal_chain.iter_session_history(resolved_dir):
                    chain_sha_after.update(hline.encode("utf-8"))
                    chain_lines_after += 1
                result.verified_conservation = (
                    chain_sha_after.hexdigest() == chain_sha_before.hexdigest()
                    and chain_lines_after == chain_lines_before
                )
                if not result.verified_conservation:
                    result.reason = (
                        f"conservation mismatch via journal_chain: lines "
                        f"{chain_lines_after} vs {chain_lines_before}"
                    )
                    return result
    except SessionOwnershipError as exc:
        result.status = "skipped"
        result.reason = str(exc)
        return result
    except BaseException as exc:
        if seg_fh is not None:
            with contextlib.suppress(OSError):
                seg_fh.close()
        if head_body_fh is not None:
            with contextlib.suppress(OSError):
                head_body_fh.close()
        # Never delete published segments after the new head references them!
        if not head_published:
            for p in moved_segments:
                with contextlib.suppress(OSError):
                    p.unlink(missing_ok=True)
        for p in tmp_files:
            with contextlib.suppress(OSError):
                p.unlink(missing_ok=True)
        if not isinstance(exc, Exception):
            raise
        result.reason = str(exc)
        return result
    finally:
        for p in tmp_files:
            with contextlib.suppress(OSError):
                p.unlink(missing_ok=True)

    result.status = "chunked"
    return result


def chunk_inactive_sessions(
    session_state_dir: Path,
    *,
    threshold_bytes: int = DEFAULT_THRESHOLD_BYTES,
    max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
    min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS,
    fallback_tail_bytes: int = DEFAULT_FALLBACK_TAIL_BYTES,
    drop_noise_in_head: bool = True,
    backup_root: Path | None = None,
    excluded_backup_roots: tuple[Path, ...] = (),
    session_ids: list[str] | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    verify: bool = True,
    verbose: bool = False,
) -> ChunkSummary:
    """Scan ``session_state_dir`` and chunk oversized idle ``events.jsonl`` logs."""
    summary = ChunkSummary(
        threshold_bytes=threshold_bytes,
        max_chunk_bytes=max_chunk_bytes,
        dry_run=dry_run,
        backup_root=str(backup_root) if backup_root is not None else None,
    )
    if not is_plain_directory(session_state_dir):
        return summary

    wanted = set(session_ids) if session_ids else None
    entries: list[tuple[int, Path]] = []
    for child in session_state_dir.iterdir():
        if not is_plain_directory(child):
            continue
        if wanted is not None and child.name not in wanted:
            continue
        events_path = child / journal_chain.HEAD_SEGMENT
        if not events_path.exists() or not journal_chain.is_plain_segment(events_path):
            continue
        summary.scanned += 1
        try:
            size = events_path.stat().st_size
        except OSError:
            continue
        if size < threshold_bytes:
            summary.skipped_small += 1
            continue
        entries.append((size, child))

    entries.sort(key=lambda item: (-item[0], item[1].name))

    effective_excluded = (*excluded_backup_roots, session_state_dir.expanduser().resolve())
    # Apply --limit to eligible non-skipped attempts (not before skipping active sessions).
    attempted = 0
    for _, session_dir in entries:
        if limit is not None and attempted >= limit:
            break
        if verbose:
            print(f"session-sync chunk-events: processing {session_dir.name}...", file=sys.stderr)
        try:
            res = chunk_session(
                session_dir,
                threshold_bytes=threshold_bytes,
                max_chunk_bytes=max_chunk_bytes,
                min_idle_seconds=min_idle_seconds,
                fallback_tail_bytes=fallback_tail_bytes,
                drop_noise_in_head=drop_noise_in_head,
                backup_root=backup_root,
                excluded_backup_roots=effective_excluded,
                dry_run=dry_run,
                verify=verify,
            )
        except OSError as exc:
            res = ChunkResult(
                session_dir.name,
                str(session_dir / journal_chain.HEAD_SEGMENT),
                0,
                "failed",
                str(exc),
            )
        if res.status == "skipped" and res.reason != "below-threshold":
            summary.skipped_active += 1
        else:
            summary.candidates += 1
            attempted += 1
        summary.results.append(res)
        if res.status == "chunked":
            summary.chunked += 1
            summary.bytes_before += res.original_bytes
            summary.bytes_after += res.final_bytes or 0
            if res.backup is not None:
                summary.backup_bytes += res.backup.compressed_bytes
        elif res.status == "failed":
            summary.failed.append(f"{res.session_id}: {res.reason}")

    return summary
