"""Offline bounded-chunk splitting for oversized ``events.jsonl`` logs.

Splits an idle session's monolithic ``events.jsonl`` into bounded archived
segments (``events.1.jsonl`` .. ``events.N.jsonl``, each ``<= max_chunk_bytes``)
chained with ``session.journal_link`` records, plus a compact standalone head
``events.jsonl`` retaining root session state and the active context window.

Both passes stream in O(1) memory (the head replay is staged directly to disk),
and a verified lossless ZIP backup of the untouched pre-chunk ``events.jsonl``
is written outside ``session-state/`` before any live mutation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_logger import journal_chain
from agent_logger.sync.events_chunk_backup import (
    DEFAULT_BACKUP_SUBDIR,
    BackupError,
    BackupInfo,
    RestoreResult,
    create_events_backup,
    is_plain_directory,
    resolve_backup_root,
    restore_events_backup,
    validate_session_id,
)
from agent_logger.sync.events_chunk_schema import (
    FALLBACK_ACCOUNTING_TYPES,
    HEAD_REPLAY_NOISE_TYPES,
    LATEST_STATE_TYPES,
    is_checkpoint_eligible_event,
    make_journal_link_line,
    mark_checkpoint,
    skill_content_id,
    utc_now_iso,
)
from agent_logger.sync.events_prune import (
    _event_is_child_owned,
    _is_applied_compaction,
    session_is_idle,
)
from agent_logger.sync.events_rotate import session_in_use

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


def _parse_existing_prefix(events_path: Path) -> tuple[str | None, int]:
    """Return ``(previousFile, prefix_line_count)`` for ``events_path``."""
    prefix = journal_chain.PrefixFilter()
    previous: str | None = None
    skip = 0
    with open(events_path, "rb") as fh:
        while prefix.state != "done":
            raw = fh.readline()
            if not raw:
                break
            history, found = prefix.accept(raw)
            if history:
                break
            previous = previous or found
            skip += 1
    return previous, skip


def _read_last_event_id(path: Path) -> str | None:
    size = path.stat().st_size
    if size == 0:
        return None
    window = min(size, 256 * 1024)
    with open(path, "rb") as fh:
        fh.seek(size - window)
        data = fh.read()
    for raw in reversed(data.splitlines()):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict):
            ev_id = obj.get("id")
            if isinstance(ev_id, str):
                return ev_id
    return None


def _extract_id(raw: bytes | None) -> str | None:
    if not raw or b'"id"' not in raw:
        return None
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    if isinstance(obj, dict):
        ev_id = obj.get("id")
        if isinstance(ev_id, str):
            return ev_id
    return None


def chunk_session(
    session_dir: Path,
    *,
    threshold_bytes: int = DEFAULT_THRESHOLD_BYTES,
    max_chunk_bytes: int = DEFAULT_MAX_CHUNK_BYTES,
    min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS,
    fallback_tail_bytes: int = DEFAULT_FALLBACK_TAIL_BYTES,
    drop_noise_in_head: bool = True,
    backup_root: Path | None = None,
    dry_run: bool = False,
    verify: bool = True,
) -> ChunkResult:
    """Split one idle session's ``events.jsonl`` into bounded segments + compact head."""
    raw_session_dir = session_dir.expanduser()
    session_id = raw_session_dir.name
    events_path_hint = raw_session_dir / journal_chain.HEAD_SEGMENT

    # Reject symlinked or junctioned session directories BEFORE resolving.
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

    prev_seg_name, prefix_lines = _parse_existing_prefix(events_path)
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
    max_existing = max(existing_nums) if existing_nums else 0
    if max_existing > base_seg_num:
        result.reason = (
            f"higher-numbered segment events.{max_existing}.jsonl exists beyond head link {prev_seg_name}"
        )
        return result

    # ------------------------------------------------------------------
    # Pass 1: streaming scan (O(1) memory)
    # ------------------------------------------------------------------
    sha_before = hashlib.sha256()
    new_history_lines = 0
    new_history_bytes = 0
    max_raw_history_line_bytes = 0

    session_start_idx: int | None = None
    session_start_raw: bytes | None = None
    last_context_cleared_idx: int | None = None
    last_compaction_idx: int | None = None

    turn_boundary_offsets: list[tuple[int, int]] = []
    state_events: list[tuple[int, str, str | None]] = []
    accounting_events: list[tuple[int, str]] = []
    schedule_events: list[tuple[int, str]] = []
    skill_body_defs: dict[str, int] = {}
    skill_refs: list[tuple[int, str]] = []
    binary_asset_defs: dict[str, int] = {}
    binary_asset_refs: list[tuple[int, str]] = []

    cum_bytes = 0
    last_raw_ends_newline = True
    with open(events_path, "rb") as fh:
        for idx, raw in enumerate(fh):
            last_raw_ends_newline = raw.endswith(b"\n")
            raw_len = len(raw)
            if idx >= prefix_lines:
                new_history_lines += 1
                new_history_bytes += raw_len
                if raw_len > max_raw_history_line_bytes:
                    max_raw_history_line_bytes = raw_len
                sha_before.update(raw)

            if idx == 0 and prev_seg_name is not None:
                cum_bytes += raw_len
                continue

            if b'"assetId"' in raw and b'"session.binary_asset"' not in raw:
                for m in _ASSET_ID_RE.finditer(raw):
                    binary_asset_refs.append((idx, m.group(1).decode("utf-8", errors="ignore")))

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
                elif t == "session.context_cleared" and not is_child:
                    last_context_cleared_idx = idx
                elif t == "session.compaction_complete" and not is_child:
                    if _is_applied_compaction(parsed):
                        last_compaction_idx = idx
                elif t == "instruction.update" and not is_child:
                    iname = data.get("name")
                    state_events.append((idx, t, iname if isinstance(iname, str) else None))
                elif t == "system.message" and not is_child:
                    role = data.get("role")
                    sname = data.get("name")
                    state_events.append((idx, t, f"{role or 'system'}:{sname or ''}"))
                elif t in LATEST_STATE_TYPES and not is_child:
                    state_events.append((idx, t, None))
                elif t in FALLBACK_ACCOUNTING_TYPES and not is_child:
                    accounting_events.append((idx, t))
                elif (
                    t
                    in (
                        "session.schedule_created",
                        "session.schedule_cancelled",
                        "session.schedule_rearmed",
                    )
                    and not is_child
                ):
                    schedule_events.append((idx, t))
                elif t == "user.message" and not is_child:
                    turn_boundary_offsets.append((idx, cum_bytes))
                elif t in ("skill.invoked", "skill.context_delivered"):
                    content = data.get("content")
                    if isinstance(content, str):
                        cid = skill_content_id(content)
                        if cid not in skill_body_defs:
                            skill_body_defs[cid] = idx
                elif t in ("skill.invoked_ref", "skill.context_delivered_ref"):
                    ref_cid = data.get("contentId")
                    if isinstance(ref_cid, str):
                        skill_refs.append((idx, ref_cid))
                elif t == "session.binary_asset":
                    aid = data.get("assetId")
                    if isinstance(aid, str) and aid not in binary_asset_defs:
                        binary_asset_defs[aid] = idx

            cum_bytes += raw_len

    result.original_history_lines = new_history_lines
    if new_history_lines == 0:
        result.status = "skipped"
        result.reason = "no-new-history"
        return result

    if not last_raw_ends_newline:
        result.reason = "incomplete trailing record (missing newline)"
        return result

    if session_start_raw is None:
        result.reason = "session.start not found in events.jsonl"
        return result

    # Reject indivisible records exceeding max_chunk_bytes up front (before
    # writing any backup or staging files).
    if max_raw_history_line_bytes > max_chunk_bytes:
        result.reason = (
            f"record size ({max_raw_history_line_bytes} bytes) exceeds "
            f"max_chunk_bytes ({max_chunk_bytes})"
        )
        return result

    if last_context_cleared_idx is not None or last_compaction_idx is not None:
        cc = last_context_cleared_idx if last_context_cleared_idx is not None else -1
        cp = last_compaction_idx if last_compaction_idx is not None else -1
        if cc >= cp:
            boundary_idx = cc
            boundary_type = "session.context_cleared"
        else:
            boundary_idx = cp
            boundary_type = "session.compaction_complete"
    else:
        target_offset = max(0, cum_bytes - fallback_tail_bytes)
        found_boundary: int | None = None
        for tidx, toff in turn_boundary_offsets:
            if toff >= target_offset:
                found_boundary = tidx
                break
        if found_boundary is None:
            result.status = "skipped"
            result.reason = "no-tail-boundary-within-budget"
            return result
        boundary_idx = found_boundary
        boundary_type = "fallback_tail_bytes"

    result.boundary_type = boundary_type
    result.boundary_line = boundary_idx

    selected_header_indices: set[int] = set()
    if session_start_idx is not None and session_start_idx < boundary_idx:
        selected_header_indices.add(session_start_idx)

    latest_by_key: dict[tuple[str, str | None], int] = {}
    for idx, t, subkey in state_events:
        if idx < boundary_idx:
            latest_by_key[(t, subkey)] = idx
    selected_header_indices.update(latest_by_key.values())

    tail_has_accounting = {t for idx, t in accounting_events if idx >= boundary_idx}
    latest_accounting: dict[str, int] = {}
    for idx, t in accounting_events:
        if idx < boundary_idx and t not in tail_has_accounting:
            latest_accounting[t] = idx
    selected_header_indices.update(latest_accounting.values())

    for idx, _ in schedule_events:
        if idx < boundary_idx:
            selected_header_indices.add(idx)

    anchored_skills = 0
    for ref_idx, cid in skill_refs:
        if ref_idx >= boundary_idx:
            def_idx = skill_body_defs.get(cid)
            if (
                def_idx is not None
                and def_idx < boundary_idx
                and def_idx not in selected_header_indices
            ):
                selected_header_indices.add(def_idx)
                anchored_skills += 1
    result.anchored_skill_bodies = anchored_skills

    anchored_assets = 0
    for ref_idx, aid in binary_asset_refs:
        if ref_idx >= boundary_idx:
            def_idx = binary_asset_defs.get(aid)
            if (
                def_idx is not None
                and def_idx < boundary_idx
                and def_idx not in selected_header_indices
            ):
                selected_header_indices.add(def_idx)
                anchored_assets += 1
    result.anchored_binary_assets = anchored_assets

    # Validate chunk-size feasibility including framing overhead on segments >= 2
    # before backup or mutation.
    seg_checkpoint_start_bytes = mark_checkpoint(session_start_raw)
    link_ts = utc_now_iso()
    probe_link_len = len(
        make_journal_link_line(
            session_id=session_id,
            previous_file=f"events.{max(1, base_seg_num + 999)}.jsonl",
            parent_id="00000000-0000-4000-8000-000000000000",
            timestamp=link_ts,
        )
    )
    seg2_overhead = probe_link_len + len(seg_checkpoint_start_bytes)
    will_need_seg2 = base_seg_num >= 1 or new_history_bytes > max_chunk_bytes
    if will_need_seg2 and (seg2_overhead + max_raw_history_line_bytes) > max_chunk_bytes:
        result.reason = (
            f"record ({max_raw_history_line_bytes} bytes) plus segment framing "
            f"({seg2_overhead} bytes) exceeds max_chunk_bytes ({max_chunk_bytes})"
        )
        return result

    if dry_run:
        result.status = "dry-run"
        result.reason = (
            f"would archive {new_history_lines} lines ({new_history_bytes / (1024 * 1024):.1f} MiB) "
            f"into <= {max_chunk_bytes / (1024 * 1024):.1f} MiB segments; "
            f"head from {boundary_type}@{boundary_idx}"
        )
        return result

    # ------------------------------------------------------------------
    # Step 1 (apply): Create and verify pre-chunk ZIP backup FIRST
    # ------------------------------------------------------------------
    if backup_root is not None:
        resolved_backup_root = backup_root.expanduser().resolve()
        raw_session_backup_dir = resolved_backup_root / session_id
        if raw_session_backup_dir.exists() and not is_plain_directory(raw_session_backup_dir):
            result.reason = "session backup directory must be a plain directory"
            return result
        resolved_session_backup_dir = raw_session_backup_dir.resolve()
        for candidate in (resolved_backup_root, resolved_session_backup_dir):
            try:
                candidate.relative_to(resolved_dir)
            except ValueError:
                pass
            else:
                result.reason = "backup directory must be outside session directory"
                return result
        try:
            result.backup = create_events_backup(
                events_path,
                resolved_backup_root,
                session_id=session_id,
                head_previous_file=prev_seg_name,
                max_chunk_bytes=max_chunk_bytes,
            )
        except (BackupError, OSError) as exc:
            result.reason = f"backup failed: {exc}"
            return result

    # ------------------------------------------------------------------
    # Pass 2: stream bounded archived segments AND stream compact head
    #         replay directly to disk (O(1) memory)
    # ------------------------------------------------------------------
    tmp_files: list[Path] = []
    moved_segments: list[Path] = []
    committed_segments: list[tuple[Path, Path, SegmentInfo]] = []
    dropped_unknown = 0
    head_replay_count = 0
    head_replay_first_type: str | None = None

    current_seg_num = base_seg_num + 1
    prev_file_for_seg: str | None = prev_seg_name
    prev_last_id: str | None = (
        _read_last_event_id(resolved_dir / prev_seg_name) if prev_seg_name else None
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
        seg_fh = open(seg_tmp, "wb")
        seg_bytes = 0
        seg_orig_lines = 0
        seg_total_lines = 0
        last_raw_in_seg = None
        if current_seg_num >= 2:
            assert prev_file_for_seg is not None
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
        extracted = _extract_id(last_raw_in_seg)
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
        head_body_fh = open(head_body_tmp, "wb")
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
        with open(head_tmp, "wb") as hfh, open(head_body_tmp, "rb") as bfh:
            hfh.write(head_link_bytes)
            head_bytes += len(head_link_bytes)
            if prepend_start:
                hfh.write(seg_checkpoint_start_bytes)
                head_bytes += len(seg_checkpoint_start_bytes)
            while True:
                chunk = bfh.read(_COPY_CHUNK_BYTES)
                if not chunk:
                    break
                hfh.write(chunk)
                head_bytes += len(chunk)
            hfh.flush()
            os.fsync(hfh.fileno())
        head_body_tmp.unlink(missing_ok=True)

        # Re-check directory type, lock state, and unchanged source file before commit.
        if not is_plain_directory(raw_session_dir):
            raise RuntimeError("session directory changed or became a link during chunking")
        in_use_now = session_in_use(resolved_dir)
        if in_use_now:
            raise RuntimeError(f"session became active during chunking ({in_use_now})")
        st_now = events_path.stat()
        if st_now.st_size != st.st_size or st_now.st_mtime_ns != st.st_mtime_ns:
            raise RuntimeError("events.jsonl changed while chunking; aborting commit")

        for seg_tmp_path, seg_final_path, _ in committed_segments:
            if seg_final_path.exists():
                raise RuntimeError(f"refusing to overwrite existing segment {seg_final_path.name}")
            os.replace(seg_tmp_path, seg_final_path)
            moved_segments.append(seg_final_path)

        os.replace(head_tmp, events_path)
    except BaseException as exc:
        if seg_fh is not None:
            try:
                seg_fh.close()
            except OSError:
                pass
        if head_body_fh is not None:
            try:
                head_body_fh.close()
            except OSError:
                pass
        for p in moved_segments:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        for p in tmp_files:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        result.reason = str(exc)
        return result

    result.segments = [info for _, _, info in committed_segments]
    result.final_bytes = head_bytes
    result.new_head_lines = 1 + head_replay_count + (1 if prepend_start else 0)

    if verify:
        sha_after = hashlib.sha256()
        count_after = 0
        for _, seg_final_path, info in committed_segments:
            skip = 2 if info.previous_file is not None else 0
            with open(seg_final_path, "rb") as sfh:
                for i, raw in enumerate(sfh):
                    if i < skip:
                        continue
                    sha_after.update(raw)
                    count_after += 1
        result.verified_conservation = (
            sha_after.hexdigest() == sha_before.hexdigest()
            and count_after == new_history_lines
        )
        if not result.verified_conservation:
            result.reason = (
                f"conservation mismatch: lines {count_after} vs {new_history_lines}"
            )
            return result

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
    if limit is not None:
        entries = entries[:limit]

    for _, session_dir in entries:
        if verbose:
            print(f"session-sync chunk-events: processing {session_dir.name}...", file=sys.stderr)
        res = chunk_session(
            session_dir,
            threshold_bytes=threshold_bytes,
            max_chunk_bytes=max_chunk_bytes,
            min_idle_seconds=min_idle_seconds,
            fallback_tail_bytes=fallback_tail_bytes,
            drop_noise_in_head=drop_noise_in_head,
            backup_root=backup_root,
            dry_run=dry_run,
            verify=verify,
        )
        if res.status == "skipped" and res.reason != "below-threshold":
            summary.skipped_active += 1
        else:
            summary.candidates += 1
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
