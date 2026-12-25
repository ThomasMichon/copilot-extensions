"""Safe, idempotent offline repair for already-chunked ``events.jsonl`` heads.

Repairs idle sessions whose compact head ``events.jsonl`` was produced without
prior durable root ``session.context_cleared`` / ``session.compaction_complete``
markers (or post-clear CAR witnesses), recovering the missing markers from the
archived ``events.1..N.jsonl`` predecessor chain while preserving every byte of
post-chunk appended events verbatim.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_logger import journal_chain
from agent_logger.sync.events_chunk_backup import (
    BackupError,
    BackupInfo,
    SessionOwnershipError,
    acquire_session_ownership,
    create_events_backup,
    is_plain_directory,
    open_private_binary,
    validate_session_backup_dir,
)
from agent_logger.sync.events_chunk_recovery import (
    PostClearWitnessTracker,
    RecoveryParityError,
    count_head_window_events,
    durable_root_tool_complete,
    event_dedup_key,
    extract_asset_ids,
    has_non_empty_initial_message,
    inspect_recovery_checkpoints,
    is_durable_root_compaction_complete,
    is_durable_root_context_cleared,
    is_human_directed_user_message,
    is_qualifying_post_clear_user_message,
    journal_history_digest,
    non_bookkeeping_tool_call_id,
    reduce_prior_compaction_complete,
    reduce_prior_context_cleared,
    verify_head_recovery_parity,
)
from agent_logger.sync.events_chunk_schema import (
    FALLBACK_ACCOUNTING_TYPES,
    LATEST_STATE_TYPES,
    is_checkpoint_eligible_event,
    parse_existing_prefix,
    resolve_prior_chunk_anchors,
)
from agent_logger.sync.events_prune import _is_applied_compaction, session_is_idle
from agent_logger.sync.events_rotate import session_in_use
from agent_logger.sync.provenance import durable_replace

_COPY_CHUNK_BYTES = 1024 * 1024
_DEFAULT_BACKUP_MAX_CHUNK_BYTES = 100 * 1024 * 1024
_PRE_BOUNDARY_STATE_TYPES: frozenset[str] = (
    LATEST_STATE_TYPES
    | FALLBACK_ACCOUNTING_TYPES
    | frozenset(
        {
            "session.start",
            "instruction.update",
            "session.schedule_created",
            "session.schedule_cancelled",
            "session.schedule_rearmed",
            "skill.invoked",
            "skill.context_delivered",
            "session.binary_asset",
        }
    )
)


@dataclass
class RepairResult:
    """Outcome of inspecting or repairing one chunked session head."""

    session_id: str
    events_path: str
    original_bytes: int
    status: str
    reason: str = ""
    final_bytes: int | None = None
    missing_clears: int = 0
    missing_compactions: int = 0
    missing_witnesses: int = 0
    head_clears_before: int = 0
    head_clears_after: int = 0
    required_recovery_window: int = 0
    post_chunk_bytes_preserved: int = 0
    backup: BackupInfo | None = None
    verified_conservation: bool = False
    verified_recovery_parity: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "events_path": self.events_path,
            "original_bytes": self.original_bytes,
            "final_bytes": self.final_bytes,
            "status": self.status,
            "reason": self.reason,
            "missing_clears": self.missing_clears,
            "missing_compactions": self.missing_compactions,
            "missing_witnesses": self.missing_witnesses,
            "head_clears_before": self.head_clears_before,
            "head_clears_after": self.head_clears_after,
            "required_recovery_window": self.required_recovery_window,
            "post_chunk_bytes_preserved": self.post_chunk_bytes_preserved,
            "backup": self.backup.to_dict() if self.backup is not None else None,
            "verified_conservation": self.verified_conservation,
            "verified_recovery_parity": self.verified_recovery_parity,
        }


@dataclass
class RepairSummary:
    """Aggregate summary of scanning or repairing chunked sessions."""

    dry_run: bool
    backup_root: str | None = None
    scanned: int = 0
    skipped_unlinked: int = 0
    skipped_active: int = 0
    skipped_compatible: int = 0
    candidates: int = 0
    repaired: int = 0
    backup_bytes: int = 0
    failed: list[str] = field(default_factory=list)
    results: list[RepairResult] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "backup_root": self.backup_root,
            "scanned": self.scanned,
            "skipped_unlinked": self.skipped_unlinked,
            "skipped_active": self.skipped_active,
            "skipped_compatible": self.skipped_compatible,
            "candidates": self.candidates,
            "repaired": self.repaired,
            "backup_bytes": self.backup_bytes,
            "failed": self.failed,
            "results": [r.to_dict() for r in self.results],
        }


def _collect_verified_predecessors(
    session_dir: Path,
    first_previous: str,
) -> list[tuple[str, int]]:
    """Return ``[(segment_name, skip_lines), ...]`` oldest-first; fail closed on any gap."""
    plan: list[tuple[str, int]] = []
    current_name: str | None = first_previous
    current_num: int | None = None
    while current_name is not None and len(plan) < 100_000:
        num = journal_chain.segment_number(current_name)
        if num is None or (current_num is not None and num >= current_num):
            raise RuntimeError(f"invalid predecessor link: {current_name!r}")
        seg_path = session_dir / current_name
        if not seg_path.exists() or not journal_chain.is_plain_segment(seg_path):
            raise RuntimeError(f"required predecessor segment missing or invalid: {current_name}")
        next_prev, skip = parse_existing_prefix(seg_path)
        plan.append((current_name, skip))
        current_num = num
        current_name = next_prev
    plan.reverse()
    return plan


def _iter_archived_predecessor_lines(
    session_dir: Path,
    plan: list[tuple[str, int]],
) -> Iterator[tuple[int, bytes]]:
    """Yield ``(seq_idx, raw_line)`` across archived segments oldest-first (excluding prefixes)."""
    seq = 0
    for seg_name, skip in plan:
        seg_path = session_dir / seg_name
        with open(seg_path, "rb") as fh:
            for idx, raw in enumerate(fh):
                if idx < skip:
                    continue
                yield seq, raw
                seq += 1


@dataclass
class _HeadInspection:
    link_raw: bytes
    prefix_raw_lines: list[bytes]
    prefix_events: list[dict[str, Any] | None]
    post_chunk_byte_offset: int
    last_raw_ends_newline: bool
    head_existing_keys: set[tuple[str, ...]]
    head_clear_keys: set[tuple[str, ...]]
    head_compaction_keys: set[tuple[str, ...]]
    head_asset_defs: set[str]
    prefix_clear_count: int
    post_chunk_clear_count: int
    default_insert_pos: int
    prefix_last_clear_pos: int | None
    head_has_qualifying_user_after_boundary: bool
    head_has_rollover_progress_after_boundary: bool


def _inspect_head_for_repair(events_path: Path, prefix_lines: int) -> _HeadInspection:
    link_raw = b""
    prefix_raw_lines: list[bytes] = []
    prefix_events: list[dict[str, Any] | None] = []
    head_existing_keys: set[tuple[str, ...]] = set()
    head_clear_keys: set[tuple[str, ...]] = set()
    head_compaction_keys: set[tuple[str, ...]] = set()
    head_asset_defs: set[str] = set()
    prefix_clear_count = 0
    post_chunk_clear_count = 0
    prefix_last_clear_pos: int | None = None
    default_insert_pos: int | None = None
    post_chunk_byte_offset = 0
    last_raw_ends_newline = True

    post_chunk_has_qualifying_user = False
    post_chunk_has_rollover_progress = False
    post_chunk_open_tools: dict[str, bool] = {}

    offset = 0
    with open(events_path, "rb") as fh:
        for idx, raw in enumerate(fh):
            last_raw_ends_newline = raw.endswith(b"\n")
            if idx == 0:
                link_raw = raw
                offset += len(raw)
                continue
            if idx < prefix_lines:
                prefix_raw_lines.append(raw)
                offset += len(raw)
                ev: dict[str, Any] | None = None
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        ev = parsed
                except ValueError:
                    ev = None
                prefix_events.append(ev)
                if ev is not None:
                    key = event_dedup_key(ev)
                    head_existing_keys.add(key)
                    t = ev.get("type")
                    pos = len(prefix_raw_lines) - 1
                    if is_durable_root_context_cleared(ev):
                        prefix_clear_count += 1
                        head_clear_keys.add(key)
                        prefix_last_clear_pos = pos
                        if default_insert_pos is None and pos >= 1:
                            default_insert_pos = pos
                    elif is_durable_root_compaction_complete(ev):
                        head_compaction_keys.add(key)
                        if default_insert_pos is None and pos >= 1 and _is_applied_compaction(ev):
                            default_insert_pos = pos
                    elif t == "session.binary_asset":
                        data = ev.get("data")
                        if isinstance(data, dict) and isinstance(data.get("assetId"), str):
                            head_asset_defs.add(data["assetId"])
                    elif (
                        default_insert_pos is None
                        and pos >= 1
                        and isinstance(t, str)
                        and t not in _PRE_BOUNDARY_STATE_TYPES
                    ):
                        default_insert_pos = pos
                continue

            if idx == prefix_lines:
                post_chunk_byte_offset = offset
            offset += len(raw)

            if (
                b'"session.context_cleared"' in raw
                or b'"session.compaction_complete"' in raw
                or b'"user.message"' in raw
                or b'"tool.execution_start"' in raw
                or b'"tool.execution_complete"' in raw
            ):
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(parsed, dict):
                    continue
                key = event_dedup_key(parsed)
                head_existing_keys.add(key)
                if is_durable_root_context_cleared(parsed):
                    post_chunk_clear_count += 1
                    head_clear_keys.add(key)
                elif is_durable_root_compaction_complete(parsed):
                    head_compaction_keys.add(key)
                elif is_qualifying_post_clear_user_message(parsed):
                    post_chunk_has_qualifying_user = True
                    if is_human_directed_user_message(parsed):
                        post_chunk_has_rollover_progress = True
                        post_chunk_open_tools.clear()
                elif not post_chunk_has_rollover_progress:
                    start_cid = non_bookkeeping_tool_call_id(parsed)
                    if start_cid is not None and len(post_chunk_open_tools) < 256:
                        post_chunk_open_tools[start_cid] = True
                    else:
                        done = durable_root_tool_complete(parsed)
                        if done is not None:
                            matched = post_chunk_open_tools.pop(done[0], False)
                            if matched and done[1]:
                                post_chunk_has_rollover_progress = True
                                post_chunk_open_tools.clear()

    if post_chunk_byte_offset == 0:
        post_chunk_byte_offset = offset

    resolved_insert_pos = (
        default_insert_pos
        if default_insert_pos is not None
        else len(prefix_raw_lines)
    )
    if resolved_insert_pos == 0 and prefix_raw_lines:
        resolved_insert_pos = 1

    # Check whether the active portion of the head prefix (after the last clear in
    # the prefix, or from resolved_insert_pos onward when the last clear was dropped)
    # plus post-chunk turns already satisfy post-clear CAR invariants.
    scan_start = (
        prefix_last_clear_pos + 1
        if prefix_last_clear_pos is not None
        else resolved_insert_pos
    )
    head_has_qualifying_user = post_chunk_has_qualifying_user
    head_has_rollover_progress = post_chunk_has_rollover_progress
    prefix_open_tools: dict[str, bool] = {}
    for ev in prefix_events[scan_start:]:
        if ev is None:
            continue
        if is_qualifying_post_clear_user_message(ev):
            head_has_qualifying_user = True
            if is_human_directed_user_message(ev):
                head_has_rollover_progress = True
                prefix_open_tools.clear()
        elif not head_has_rollover_progress:
            start_cid = non_bookkeeping_tool_call_id(ev)
            if start_cid is not None and len(prefix_open_tools) < 256:
                prefix_open_tools[start_cid] = True
            else:
                done = durable_root_tool_complete(ev)
                if done is not None:
                    matched = prefix_open_tools.pop(done[0], False)
                    if matched and done[1]:
                        head_has_rollover_progress = True
                        prefix_open_tools.clear()

    return _HeadInspection(
        link_raw=link_raw,
        prefix_raw_lines=prefix_raw_lines,
        prefix_events=prefix_events,
        post_chunk_byte_offset=post_chunk_byte_offset,
        last_raw_ends_newline=last_raw_ends_newline,
        head_existing_keys=head_existing_keys,
        head_clear_keys=head_clear_keys,
        head_compaction_keys=head_compaction_keys,
        head_asset_defs=head_asset_defs,
        prefix_clear_count=prefix_clear_count,
        post_chunk_clear_count=post_chunk_clear_count,
        default_insert_pos=resolved_insert_pos,
        prefix_last_clear_pos=prefix_last_clear_pos,
        head_has_qualifying_user_after_boundary=head_has_qualifying_user,
        head_has_rollover_progress_after_boundary=head_has_rollover_progress,
    )


def _encode_checkpoint_event(ev: dict[str, Any]) -> bytes:
    copy = dict(ev)
    copy["checkpoint"] = True
    return (json.dumps(copy, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _build_repaired_prefix(
    head: _HeadInspection,
    missing_items: list[tuple[int, bytes]],
    archive_key_to_seq: dict[tuple[str, ...], int],
    prior_asset_anchors: list[bytes],
) -> list[bytes]:
    """Merge recovered checkpoint markers into the head prefix in chronological order."""
    rebuilt: list[bytes] = []
    pending = sorted(missing_items, key=lambda item: item[0])
    pending_idx = 0

    for pos, raw in enumerate(head.prefix_raw_lines):
        if pos == 0:
            # Preserve line 1 (session.start) first, then any newly anchored binary assets.
            rebuilt.append(raw)
            rebuilt.extend(prior_asset_anchors)
            continue

        ev = head.prefix_events[pos]
        ev_seq: int | None = None
        if ev is not None:
            ev_seq = archive_key_to_seq.get(event_dedup_key(ev))

        if ev_seq is not None:
            while pending_idx < len(pending) and pending[pending_idx][0] < ev_seq:
                rebuilt.append(pending[pending_idx][1])
                pending_idx += 1
        elif pos == head.default_insert_pos:
            while pending_idx < len(pending):
                rebuilt.append(pending[pending_idx][1])
                pending_idx += 1

        rebuilt.append(raw)

    while pending_idx < len(pending):
        rebuilt.append(pending[pending_idx][1])
        pending_idx += 1

    return rebuilt


def repair_session_head(
    session_dir: Path,
    *,
    min_idle_seconds: float = 1800.0,
    backup_root: Path | None = None,
    excluded_backup_roots: tuple[Path, ...] = (),
    dry_run: bool = True,
    verify: bool = True,
) -> RepairResult:
    """Safely repair an idle chunked session's compact head ``events.jsonl``.

    Recovers missing durable root ``session.context_cleared`` / reduced
    ``session.compaction_complete`` markers and any missing post-clear CAR
    witness events from archived ``events.1..N.jsonl`` segments, while
    preserving every byte of post-chunk appended events verbatim.
    """
    raw_session_dir = session_dir.expanduser()
    session_id = raw_session_dir.name
    events_path_hint = raw_session_dir / journal_chain.HEAD_SEGMENT

    if not is_plain_directory(raw_session_dir):
        return RepairResult(session_id, str(events_path_hint), 0, "skipped", "not-plain-directory")

    resolved_dir = raw_session_dir.resolve()
    events_path = resolved_dir / journal_chain.HEAD_SEGMENT
    if not events_path.exists():
        return RepairResult(session_id, str(events_path), 0, "skipped", "missing")
    if not journal_chain.is_plain_segment(events_path):
        return RepairResult(session_id, str(events_path), 0, "skipped", "not-regular-file")

    try:
        st = events_path.stat()
    except OSError as exc:
        return RepairResult(session_id, str(events_path), 0, "failed", str(exc))

    size = st.st_size
    result = RepairResult(
        session_id=session_id,
        events_path=str(events_path),
        original_bytes=size,
        status="failed",
    )

    try:
        prev_seg_name, prefix_lines = parse_existing_prefix(events_path)
    except OSError as exc:
        result.reason = str(exc)
        return result

    if prev_seg_name is None:
        result.status = "skipped"
        result.reason = "not-chunked"
        return result

    in_use = session_in_use(resolved_dir)
    if in_use:
        result.status = "skipped"
        result.reason = in_use
        return result

    if not session_is_idle(events_path, min_idle_seconds=min_idle_seconds):
        result.status = "skipped"
        result.reason = "recently-written"
        return result

    try:
        recovery_state = inspect_recovery_checkpoints(resolved_dir, session_id)
    except RecoveryParityError as exc:
        result.reason = str(exc)
        return result
    result.required_recovery_window = recovery_state.required_root_window

    try:
        predecessor_plan = _collect_verified_predecessors(resolved_dir, prev_seg_name)
        head = _inspect_head_for_repair(events_path, prefix_lines)
    except (OSError, RuntimeError) as exc:
        result.reason = str(exc)
        return result

    if not head.last_raw_ends_newline:
        result.reason = "incomplete trailing record (missing newline)"
        return result
    if not head.prefix_raw_lines or head.prefix_events[0] is None or (
        head.prefix_events[0].get("type") != "session.start"
    ):
        result.reason = "chunked head missing leading session.start checkpoint line"
        return result

    head_clears_before = head.prefix_clear_count + head.post_chunk_clear_count
    result.head_clears_before = head_clears_before
    result.post_chunk_bytes_preserved = size - head.post_chunk_byte_offset

    # Walk archived segments oldest-first to collect ONLY missing reduced markers
    # and bounded post-clear CAR witnesses (never retaining full historical bodies).
    archived_missing_clears: list[tuple[int, dict[str, Any]]] = []
    archived_missing_compactions: list[tuple[int, dict[str, Any]]] = []
    seen_clear_keys: set[tuple[str, ...]] = set()
    seen_compaction_keys: set[tuple[str, ...]] = set()
    archive_key_to_seq: dict[tuple[str, ...], int] = {}
    witness_tracker = PostClearWitnessTracker()
    archived_witness_events: dict[int, dict[str, Any]] = {}
    last_archived_clear_seq: int | None = None
    last_archived_clear_key: tuple[str, ...] | None = None
    last_archived_applied_compaction_seq: int | None = None

    try:
        for seq, raw in _iter_archived_predecessor_lines(resolved_dir, predecessor_plan):
            needs_parse = (
                b'"session.context_cleared"' in raw
                or b'"session.compaction_complete"' in raw
                or b'"user.message"' in raw
                or (
                    witness_tracker.needs_tool_parsing()
                    and (
                        b'"tool.execution_start"' in raw
                        or b'"tool.execution_complete"' in raw
                    )
                )
            )
            if not needs_parse:
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue

            key = event_dedup_key(ev)
            if is_durable_root_context_cleared(ev):
                if key not in seen_clear_keys:
                    seen_clear_keys.add(key)
                    # Immediately strip initialMessage from any previous latest clear
                    # as soon as a newer clear supersedes it.
                    if (
                        archived_missing_clears
                        and archived_missing_clears[-1][0] == last_archived_clear_seq
                    ):
                        prev_seq, prev_ev = archived_missing_clears[-1]
                        archived_missing_clears[-1] = (
                            prev_seq,
                            reduce_prior_context_cleared(prev_ev, strip_initial_message=True),
                        )
                    archive_key_to_seq[key] = seq
                    last_archived_clear_seq = seq
                    last_archived_clear_key = key
                    if key not in head.head_clear_keys:
                        archived_missing_clears.append(
                            (seq, reduce_prior_context_cleared(ev, strip_initial_message=False))
                        )
                    witness_tracker.on_context_cleared(
                        has_initial_message=has_non_empty_initial_message(ev)
                    )
                    archived_witness_events.clear()
            elif is_durable_root_compaction_complete(ev):
                if key not in seen_compaction_keys:
                    seen_compaction_keys.add(key)
                    archive_key_to_seq[key] = seq
                    if _is_applied_compaction(ev):
                        last_archived_applied_compaction_seq = seq
                    if key not in head.head_compaction_keys:
                        archived_missing_compactions.append(
                            (seq, reduce_prior_compaction_complete(ev))
                        )
            elif witness_tracker.has_clear and is_checkpoint_eligible_event(ev, drop_noise=True):
                if ev.get("type") in (
                    "user.message",
                    "tool.execution_start",
                    "tool.execution_complete",
                ):
                    before_tokens = _tracker_candidate_tokens(witness_tracker)
                    witness_tracker.observe_event(seq, ev, len(raw), extract_asset_ids(raw))
                    after_tokens = _tracker_candidate_tokens(witness_tracker)
                    if after_tokens != before_tokens:
                        if seq in after_tokens:
                            archived_witness_events[seq] = ev
                        # Prune discarded candidates to keep memory strictly O(1).
                        for old_tok in list(archived_witness_events):
                            if old_tok not in after_tokens:
                                archived_witness_events.pop(old_tok, None)
    except OSError as exc:
        result.reason = str(exc)
        return result

    missing_items: list[tuple[int, bytes]] = []
    missing_clears = 0
    missing_compactions = 0
    missing_witnesses = 0
    needed_asset_ids: set[str] = set()

    has_later_boundary_after_last_clear = (
        last_archived_clear_seq is not None
        and last_archived_clear_key is not None
        and head.post_chunk_clear_count == 0
        and (
            (
                last_archived_applied_compaction_seq is not None
                and last_archived_applied_compaction_seq > last_archived_clear_seq
            )
            or last_archived_clear_key not in head.head_clear_keys
        )
    )

    for seq, reduced_ev in archived_missing_clears:
        if seq == last_archived_clear_seq and not has_later_boundary_after_last_clear:
            reduced_ev = reduce_prior_context_cleared(reduced_ev, strip_initial_message=True)
        missing_items.append((seq, _encode_checkpoint_event(reduced_ev)))
        missing_clears += 1

    for seq, reduced_ev in archived_missing_compactions:
        missing_items.append((seq, _encode_checkpoint_event(reduced_ev)))
        missing_compactions += 1

    if has_later_boundary_after_last_clear and witness_tracker.has_clear:
        w_tokens, w_assets = witness_tracker.select_archived_witnesses(
            head_has_qualifying_user=head.head_has_qualifying_user_after_boundary,
            head_has_rollover_progress=head.head_has_rollover_progress_after_boundary,
        )
        for tok in w_tokens:
            wev = archived_witness_events.get(tok)
            if wev is None:
                continue
            if event_dedup_key(wev) in head.head_existing_keys:
                continue
            missing_items.append((tok, _encode_checkpoint_event(wev)))
            missing_witnesses += 1
        needed_asset_ids.update(aid for aid in w_assets if aid not in head.head_asset_defs)

    result.missing_clears = missing_clears
    result.missing_compactions = missing_compactions
    result.missing_witnesses = missing_witnesses
    expected_clears_after = head_clears_before + missing_clears
    result.head_clears_after = expected_clears_after

    # Strict idempotency: already-compatible heads return skipped with zero mutation.
    if not missing_items:
        if head_clears_before < recovery_state.required_root_window:
            result.reason = (
                f"no missing markers found in archived segments, but head clear count "
                f"({head_clears_before}) is still below recovery checkpoint window "
                f"({recovery_state.required_root_window})"
            )
            return result
        result.status = "skipped"
        result.reason = "already-compatible"
        result.verified_recovery_parity = True
        return result

    if expected_clears_after < recovery_state.required_root_window:
        result.reason = (
            f"repaired head clear count ({expected_clears_after}) would still be below "
            f"recovery checkpoint required window ({recovery_state.required_root_window}); "
            f"aborting fail-closed"
        )
        return result

    prior_asset_anchors: list[bytes] = []
    if needed_asset_ids:
        prior_asset_anchors, _, still_missing_assets = resolve_prior_chunk_anchors(
            resolved_dir, set(), needed_asset_ids
        )
        if still_missing_assets:
            result.reason = (
                f"unresolved binary asset reference in witness: "
                f"{sorted(still_missing_assets)[0]}"
            )
            return result

    if dry_run:
        result.status = "dry-run"
        result.reason = (
            f"would recover {missing_clears} context_cleared, "
            f"{missing_compactions} compaction_complete, "
            f"{missing_witnesses} witness event(s); "
            f"head clears {head_clears_before} -> {expected_clears_after} "
            f"(preserving {result.post_chunk_bytes_preserved} post-chunk bytes verbatim)"
        )
        return result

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

    rebuilt_prefix = _build_repaired_prefix(
        head, missing_items, archive_key_to_seq, prior_asset_anchors
    )
    head_tmp = resolved_dir / f".events.jsonl.repair-{os.getpid()}-{secrets.token_hex(4)}.tmp"

    try:
        with acquire_session_ownership(resolved_dir):
            st_owned = events_path.stat()
            if st_owned.st_size != st.st_size or st_owned.st_mtime_ns != st.st_mtime_ns:
                result.reason = "events.jsonl changed before acquiring session ownership"
                return result
            if not session_is_idle(events_path, min_idle_seconds=min_idle_seconds):
                result.status = "skipped"
                result.reason = "recently-written"
                return result

            chain_before: tuple[str, int] | None = (
                journal_history_digest(resolved_dir) if verify else None
            )

            post_chunk_sha_before = hashlib.sha256()
            with open(events_path, "rb") as src:
                src.seek(head.post_chunk_byte_offset)
                while True:
                    chunk = src.read(_COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    post_chunk_sha_before.update(chunk)

            if backup_root is not None:
                try:
                    result.backup = create_events_backup(
                        events_path,
                        backup_root,
                        session_id=session_id,
                        head_previous_file=prev_seg_name,
                        max_chunk_bytes=_DEFAULT_BACKUP_MAX_CHUNK_BYTES,
                        excluded_roots=excluded_backup_roots,
                    )
                except (BackupError, OSError) as exc:
                    result.reason = f"backup failed: {exc}"
                    return result

            written_bytes = 0
            post_chunk_sha_after = hashlib.sha256()
            post_chunk_written = 0
            with open_private_binary(head_tmp) as dst:
                dst.write(head.link_raw)
                written_bytes += len(head.link_raw)
                for pline in rebuilt_prefix:
                    dst.write(pline)
                    written_bytes += len(pline)
                with open(events_path, "rb") as src:
                    src.seek(head.post_chunk_byte_offset)
                    while True:
                        chunk = src.read(_COPY_CHUNK_BYTES)
                        if not chunk:
                            break
                        dst.write(chunk)
                        post_chunk_sha_after.update(chunk)
                        post_chunk_written += len(chunk)
                        written_bytes += len(chunk)
                dst.flush()
                os.fsync(dst.fileno())

            if (
                post_chunk_written != result.post_chunk_bytes_preserved
                or post_chunk_sha_after.hexdigest() != post_chunk_sha_before.hexdigest()
            ):
                raise RuntimeError("post-chunk byte stream verification failed during repair")

            # Pre-publish fail-closed verification on staged head_tmp.
            tmp_prev, _ = parse_existing_prefix(head_tmp)
            if tmp_prev != prev_seg_name:
                raise RuntimeError(
                    f"repaired head link {tmp_prev!r} does not match {prev_seg_name!r}"
                )
            tmp_clears, _ = count_head_window_events(head_tmp)
            if tmp_clears != expected_clears_after:
                raise RuntimeError(
                    f"repaired head clear count mismatch: {tmp_clears} != {expected_clears_after}"
                )
            if tmp_clears < recovery_state.required_root_window:
                raise RecoveryParityError(
                    f"repaired head clear count ({tmp_clears}) below recovery checkpoint "
                    f"required window ({recovery_state.required_root_window})"
                )

            if not is_plain_directory(raw_session_dir):
                raise RuntimeError("session directory changed or became a link during repair")
            st_now = events_path.stat()
            if st_now.st_size != st.st_size or st_now.st_mtime_ns != st.st_mtime_ns:
                raise RuntimeError("events.jsonl changed while repairing; aborting commit")
            if not session_is_idle(events_path, min_idle_seconds=min_idle_seconds):
                raise RuntimeError("events.jsonl became active before repair commit")

            durable_replace(head_tmp, events_path)
            result.final_bytes = written_bytes

            if verify and chain_before is not None:
                chain_after = journal_history_digest(resolved_dir)
                result.verified_conservation = chain_after == chain_before
                if not result.verified_conservation:
                    result.reason = (
                        f"conservation mismatch via journal_chain after repair: "
                        f"lines {chain_after[1]} vs {chain_before[1]}"
                    )
                    return result

                verify_head_recovery_parity(
                    events_path,
                    resolved_dir,
                    session_id,
                    recovery_state=recovery_state,
                )
                result.verified_recovery_parity = True
    except SessionOwnershipError as exc:
        result.status = "skipped"
        result.reason = str(exc)
        return result
    except (OSError, RuntimeError, RecoveryParityError) as exc:
        result.reason = str(exc)
        return result
    finally:
        with contextlib.suppress(OSError):
            head_tmp.unlink(missing_ok=True)

    result.status = "repaired"
    return result


def _tracker_candidate_tokens(tracker: PostClearWitnessTracker) -> set[int]:
    tokens: set[int] = set()
    if tracker._current_user is not None:
        tokens.add(tracker._current_user.token)
    if tracker._current_human_user is not None:
        tokens.add(tracker._current_human_user.token)
    if tracker._current_tool_pair is not None:
        tokens.add(tracker._current_tool_pair.start_token)
        tokens.add(tracker._current_tool_pair.complete_token)
    for open_w in tracker._current_open_tools.values():
        tokens.add(open_w.token)
    return tokens


def repair_chunked_sessions(
    session_state_dir: Path,
    *,
    min_idle_seconds: float = 1800.0,
    backup_root: Path | None = None,
    excluded_backup_roots: tuple[Path, ...] = (),
    session_ids: list[str] | None = None,
    limit: int | None = None,
    dry_run: bool = True,
    verify: bool = True,
    verbose: bool = False,
) -> RepairSummary:
    """Scan ``session_state_dir`` and repair chunked idle sessions missing window markers."""
    summary = RepairSummary(
        dry_run=dry_run,
        backup_root=str(backup_root) if backup_root is not None else None,
    )
    if not is_plain_directory(session_state_dir):
        return summary

    wanted = set(session_ids) if session_ids else None
    entries: list[Path] = []
    for child in sorted(session_state_dir.iterdir(), key=lambda p: p.name):
        if not is_plain_directory(child):
            continue
        if wanted is not None and child.name not in wanted:
            continue
        events_path = child / journal_chain.HEAD_SEGMENT
        if not events_path.exists() or not journal_chain.is_plain_segment(events_path):
            continue
        summary.scanned += 1
        entries.append(child)

    effective_excluded = (*excluded_backup_roots, session_state_dir.expanduser().resolve())
    attempted = 0
    for session_dir in entries:
        if limit is not None and attempted >= limit:
            break
        if verbose:
            print(
                f"session-sync chunk-events --repair: inspecting {session_dir.name}...",
                file=sys.stderr,
            )
        try:
            res = repair_session_head(
                session_dir,
                min_idle_seconds=min_idle_seconds,
                backup_root=backup_root,
                excluded_backup_roots=effective_excluded,
                dry_run=dry_run,
                verify=verify,
            )
        except OSError as exc:
            res = RepairResult(
                session_dir.name,
                str(session_dir / journal_chain.HEAD_SEGMENT),
                0,
                "failed",
                str(exc),
            )
        if res.status == "skipped":
            if res.reason == "not-chunked":
                summary.skipped_unlinked += 1
                if wanted is not None:
                    summary.results.append(res)
                continue
            if res.reason == "already-compatible":
                summary.skipped_compatible += 1
            else:
                summary.skipped_active += 1
            summary.results.append(res)
            continue

        summary.candidates += 1
        attempted += 1
        summary.results.append(res)
        if res.status == "repaired":
            summary.repaired += 1
            if res.backup is not None:
                summary.backup_bytes += res.backup.compressed_bytes
        elif res.status == "failed":
            summary.failed.append(f"{res.session_id}: {res.reason}")

    return summary
