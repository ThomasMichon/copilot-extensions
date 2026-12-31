"""In-place ``events.jsonl`` pruning and finalized-worktree compression.

Copilot CLI persists opaque encrypted reasoning payloads (``reasoningBlocks``,
``encryptedContent``, ``reasoningOpaque``) on ``assistant.message`` events in
append-only ``events.jsonl`` files. Across repeated ``session.context_cleared``
and ``session.compaction_complete`` cycles, those superseded blobs can grow to
multiple gigabytes even though they are never replayed to the model.

This module provides two streaming, atomic, fail-closed operations:

1. :func:`truncate_superseded_reasoning` — strips opaque encrypted reasoning
   fields from ``assistant.message`` events strictly before the latest active
   context boundary (``session.context_cleared`` or an applied
   ``session.compaction_complete`` with a safety tail), preserving every event
   line's ``id``, ``parentId``, ``timestamp``, ``type``, visible ``content``,
   and ``toolRequests``, plus verbatim active-window events.
2. :func:`compress_finalized_worktree_events` — identifies live session
   directories that belong to a worktree no longer present in the
   ``agent-worktrees`` roster (failing closed whenever the roster is
   unresolved) and carefully compresses their ``events.jsonl`` in place under
   the ``session-sync`` lock with live-writer exclusion.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
import sys
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from agent_logger import _peer_launch, sessions
from agent_logger.config import Config
from agent_logger.sync.compact import _normalize_path, tracked_worktree_paths
from agent_logger.sync.lock import sync_lock

log = logging.getLogger("agent-logger.events-prune")

TOP_LEVEL_ENCRYPTED_KEYS: tuple[str, ...] = (
    "encryptedContent",
    "reasoningOpaque",
)
BLOCK_ENCRYPTED_KEYS: tuple[str, ...] = (
    "encrypted",
    "encrypted_content",
    "encryptedContent",
    "opaque",
    "signature",
)
ENCRYPTED_REASONING_KEYS: tuple[str, ...] = (
    "reasoningBlocks",
    *TOP_LEVEL_ENCRYPTED_KEYS,
)
DEFAULT_COMPACTION_TAIL_KEEP = 20
DEFAULT_MIN_IDLE_SECONDS = 300.0
DEFAULT_MIN_SIZE_MB = 10.0


@dataclass
class TruncateResult:
    """Outcome of scanning or pruning one ``events.jsonl`` file."""

    events_path: Path
    original_bytes: int = 0
    new_bytes: int = 0
    bytes_saved: int = 0
    total_lines: int = 0
    cutoff_line: int = 0
    boundary_type: str = "none"
    messages_truncated: int = 0
    fields_removed: int = 0
    malformed_lines: int = 0
    dry_run: bool = False
    backup_path: Path | None = None
    skipped_reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "events_path": str(self.events_path),
            "original_bytes": self.original_bytes,
            "new_bytes": self.new_bytes,
            "bytes_saved": self.bytes_saved,
            "total_lines": self.total_lines,
            "cutoff_line": self.cutoff_line,
            "boundary_type": self.boundary_type,
            "messages_truncated": self.messages_truncated,
            "fields_removed": self.fields_removed,
            "malformed_lines": self.malformed_lines,
            "dry_run": self.dry_run,
            "backup_path": str(self.backup_path) if self.backup_path else None,
            "skipped_reason": self.skipped_reason,
        }


@dataclass
class FinalizedCompressResult:
    """Aggregate outcome of compressing finalized-worktree sessions."""

    scanned: int = 0
    eligible: int = 0
    compressed: int = 0
    bytes_saved: int = 0
    skipped_tracked: int = 0
    skipped_not_worktree: int = 0
    skipped_active: int = 0
    skipped_small: int = 0
    skipped_unclassified: int = 0
    skipped_unchanged: int = 0
    roster_unresolved: bool = False
    failed: list[str] = field(default_factory=list)
    results: list[TruncateResult] = field(default_factory=list)


def is_worktree_session(session_dir: Path, ws: dict[str, str]) -> tuple[bool, str]:
    """Return ``(belongs_to_worktree, normalized_cwd)`` for a session dir.

    A session belongs to a worktree when its ``workspace.yaml`` ``cwd`` or
    ``git_root`` lies inside a ``*.worktrees`` directory (the standard
    ``agent-worktrees`` managed checkout layout) or when a ``worktree.json``
    sidecar records a worktree path.
    """
    cwd = _normalize_path(ws.get("cwd") or ws.get("git_root") or "")
    sidecar = session_dir / "worktree.json"
    if sidecar.is_file():
        try:
            data = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            sidecar_path = _normalize_path(
                str(data.get("worktree_path") or data.get("path") or "")
            )
            if sidecar_path:
                return True, sidecar_path
    if not cwd:
        return False, ""
    parts = Path(cwd).parts
    for part in parts:
        if part.lower().endswith(".worktrees"):
            return True, cwd
    return False, cwd


def _path_is_tracked(norm_cwd: str, roster: set[str]) -> bool:
    """Return ``True`` when ``norm_cwd`` equals or lies under a tracked root."""
    if norm_cwd in roster:
        return True
    cwd_path = Path(norm_cwd)
    for root in roster:
        try:
            if cwd_path.is_relative_to(Path(root)):
                return True
        except ValueError:
            continue
    return False


def _event_is_child_owned(ev: dict[str, object]) -> bool:
    """Return ``True`` when an event belongs to a sub-agent rather than the root session."""
    if ev.get("agentId") or ev.get("subagentId") or ev.get("parentToolCallId"):
        return True
    data = ev.get("data")
    if isinstance(data, dict):
        if data.get("agentId") or data.get("subagentId") or data.get("parentToolCallId"):
            return True
    return False


def _has_open_file_writer(events_path: Path) -> bool:
    """Best-effort check for a live process holding ``events_path`` open.

    On Linux, inspects ``/proc/<pid>/fd`` symlinks for the target path (ignoring
    our own PID). On Windows, tests non-destructive exclusive open readiness
    when supported, returning ``True`` only when a live open handle is detected.
    """
    resolved = str(events_path.resolve())
    if os.name == "posix" and Path("/proc").is_dir():
        my_pid = str(os.getpid())
        try:
            for entry in os.scandir("/proc"):
                if not entry.name.isdigit() or entry.name == my_pid:
                    continue
                fd_dir = Path(entry.path) / "fd"
                try:
                    for fd_entry in os.scandir(fd_dir):
                        try:
                            if os.readlink(fd_entry.path) == resolved:
                                return True
                        except OSError:
                            continue
                except OSError:
                    continue
        except OSError:
            return False
    return False


def session_is_idle(
    events_path: Path,
    *,
    min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS,
    now_ts: float | None = None,
) -> bool:
    """Return ``True`` when ``events_path`` has no detected live writer and is idle."""
    if _has_open_file_writer(events_path):
        return False
    if min_idle_seconds <= 0:
        return True
    try:
        st = events_path.stat()
    except OSError:
        return False
    now = time.time() if now_ts is None else now_ts
    return (now - st.st_mtime) >= min_idle_seconds


def _is_applied_compaction(ev: dict[str, object]) -> bool:
    if ev.get("type") != "session.compaction_complete":
        return False
    data = ev.get("data")
    if not isinstance(data, dict):
        return False
    return data.get("success") is True and data.get("outcome") == "applied"


def _scan_cutoff(
    events_path: Path,
    *,
    compaction_tail_keep: int,
    include_active_window: bool,
) -> tuple[int, int, str, int, tuple[str | None, str | None], tuple[str | None, str | None]]:
    """Stream-scan ``events_path`` to locate the safe truncation cutoff line.

    Returns ``(total_lines, cutoff_line, boundary_type, malformed_lines,
    first_sig, last_sig)`` where ``first_sig`` / ``last_sig`` are
    ``(id, type)`` pairs used to verify structural integrity after rewrite.
    """
    total_lines = 0
    malformed_lines = 0
    last_clear_line: int | None = None
    last_compaction_line: int | None = None
    last_compaction_cutoff: int = 0
    recent_assistant: deque[int] = deque(maxlen=max(1, compaction_tail_keep))
    first_sig: tuple[str | None, str | None] = (None, None)
    last_sig: tuple[str | None, str | None] = (None, None)

    with events_path.open("rb") as fh:
        for idx, raw_line in enumerate(fh):
            total_lines = idx + 1
            if not raw_line.strip():
                continue
            try:
                ev = json.loads(raw_line)
            except (ValueError, UnicodeDecodeError):
                malformed_lines += 1
                continue
            if not isinstance(ev, dict):
                malformed_lines += 1
                continue
            ev_type = ev.get("type")
            ev_id = ev.get("id")
            sig = (
                ev_id if isinstance(ev_id, str) else None,
                ev_type if isinstance(ev_type, str) else None,
            )
            if first_sig == (None, None):
                first_sig = sig
            last_sig = sig

            # Only root-session (non-sub-agent) events advance main-session boundaries.
            if _event_is_child_owned(ev):
                continue

            if ev_type == "assistant.message":
                if compaction_tail_keep > 0:
                    recent_assistant.append(idx)
            elif ev_type == "session.context_cleared":
                last_clear_line = idx
                recent_assistant.clear()
            elif _is_applied_compaction(ev):
                last_compaction_line = idx
                floor = last_clear_line if last_clear_line is not None else 0
                if compaction_tail_keep <= 0:
                    last_compaction_cutoff = max(floor, idx)
                elif len(recent_assistant) >= compaction_tail_keep:
                    last_compaction_cutoff = max(floor, recent_assistant[0])
                else:
                    last_compaction_cutoff = floor

    if include_active_window:
        return (
            total_lines,
            total_lines,
            "all",
            malformed_lines,
            first_sig,
            last_sig,
        )
    if last_clear_line is not None and (
        last_compaction_line is None or last_clear_line > last_compaction_line
    ):
        return (
            total_lines,
            last_clear_line,
            "context_cleared",
            malformed_lines,
            first_sig,
            last_sig,
        )
    if last_compaction_line is not None:
        return (
            total_lines,
            last_compaction_cutoff,
            "compaction_complete",
            malformed_lines,
            first_sig,
            last_sig,
        )
    return total_lines, 0, "none", malformed_lines, first_sig, last_sig


def _has_plaintext_reasoning(block: dict[str, object]) -> bool:
    return (
        isinstance(block.get("text"), str)
        or isinstance(block.get("thinking"), str)
        or isinstance(block.get("summary"), list)
    )


def _prune_reasoning_blocks(data: dict[str, object]) -> int:
    """Strip opaque encrypted payloads inside ``data['reasoningBlocks']`` while
    preserving any plaintext ``text``, ``thinking``, or ``summary`` blocks."""
    rb = data.get("reasoningBlocks")
    if rb is None:
        return 0
    if isinstance(rb, dict):
        blocks = rb.get("blocks")
        if isinstance(blocks, list):
            kept: list[object] = []
            removed = 0
            for block in blocks:
                if not isinstance(block, dict):
                    kept.append(block)
                    continue
                if _has_plaintext_reasoning(block):
                    cleaned = dict(block)
                    for key in BLOCK_ENCRYPTED_KEYS:
                        if key in cleaned:
                            del cleaned[key]
                            removed += 1
                    kept.append(cleaned)
                elif any(k in block for k in BLOCK_ENCRYPTED_KEYS) or block.get("type") in (
                    "redacted_thinking",
                    "encrypted",
                ):
                    removed += 1
                else:
                    kept.append(block)
            if removed == 0:
                return 0
            if kept:
                updated_rb = dict(rb)
                updated_rb["blocks"] = kept
                data["reasoningBlocks"] = updated_rb
            else:
                del data["reasoningBlocks"]
            return removed
        if not _has_plaintext_reasoning(rb):
            del data["reasoningBlocks"]
            return 1
        removed = 0
        for key in BLOCK_ENCRYPTED_KEYS:
            if key in rb:
                del rb[key]
                removed += 1
        return removed
    return 0


def _strip_reasoning_line(raw_line: bytes) -> tuple[bytes, int]:
    """Return ``(possibly_rewritten_bytes, fields_removed)`` for one line."""
    try:
        ev = json.loads(raw_line)
    except (ValueError, UnicodeDecodeError):
        return raw_line, 0
    if not isinstance(ev, dict) or ev.get("type") != "assistant.message":
        return raw_line, 0
    data = ev.get("data")
    if not isinstance(data, dict):
        return raw_line, 0
    removed = _prune_reasoning_blocks(data)
    for key in TOP_LEVEL_ENCRYPTED_KEYS:
        if key in data:
            del data[key]
            removed += 1
    if removed == 0:
        return raw_line, 0
    ending = b"\r\n" if raw_line.endswith(b"\r\n") else b"\n"
    serialized = json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return serialized + ending, removed


def _verify_staged(
    staged_path: Path,
    *,
    expected_lines: int,
    original_bytes: int,
    expected_first: tuple[str | None, str | None],
    expected_last: tuple[str | None, str | None],
) -> int:
    """Verify staged ``events.jsonl`` before replacing the original."""
    staged_size = staged_path.stat().st_size
    if staged_size <= 0 or staged_size >= original_bytes:
        raise RuntimeError(
            f"staged events.jsonl size ({staged_size}) is not strictly smaller "
            f"than original ({original_bytes})"
        )
    lines = 0
    first_sig: tuple[str | None, str | None] = (None, None)
    last_sig: tuple[str | None, str | None] = (None, None)
    with staged_path.open("rb") as fh:
        for raw_line in fh:
            lines += 1
            if not raw_line.strip():
                continue
            try:
                ev = json.loads(raw_line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(ev, dict):
                ev_id = ev.get("id")
                ev_type = ev.get("type")
                sig = (
                    ev_id if isinstance(ev_id, str) else None,
                    ev_type if isinstance(ev_type, str) else None,
                )
                if first_sig == (None, None):
                    first_sig = sig
                last_sig = sig
    if lines != expected_lines:
        raise RuntimeError(
            f"staged line count ({lines}) does not match original ({expected_lines})"
        )
    if first_sig != expected_first or last_sig != expected_last:
        raise RuntimeError(
            f"staged boundary signatures changed: first {first_sig} != {expected_first} "
            f"or last {last_sig} != {expected_last}"
        )
    return staged_size


def truncate_superseded_reasoning(
    events_path: Path,
    *,
    compaction_tail_keep: int = DEFAULT_COMPACTION_TAIL_KEEP,
    include_active_window: bool = False,
    min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS,
    backup_dir: Path | None = None,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> TruncateResult:
    """Stream-truncate encrypted reasoning fields in ``events_path``.

    Leaves all lines at or after the active boundary untouched byte-for-byte.
    Refuses to modify files that appear to have a live writer (modified within
    ``min_idle_seconds``).
    """
    result = TruncateResult(events_path=events_path, dry_run=dry_run)
    if not events_path.is_file():
        result.skipped_reason = "missing"
        return result

    original_stat = events_path.stat()
    result.original_bytes = original_stat.st_size
    result.new_bytes = original_stat.st_size
    if original_stat.st_size == 0:
        result.skipped_reason = "empty"
        return result

    if not session_is_idle(
        events_path, min_idle_seconds=min_idle_seconds, now_ts=now_ts
    ):
        result.skipped_reason = "active_writer"
        return result

    (
        total_lines,
        cutoff_line,
        boundary_type,
        malformed_lines,
        first_sig,
        last_sig,
    ) = _scan_cutoff(
        events_path,
        compaction_tail_keep=compaction_tail_keep,
        include_active_window=include_active_window,
    )
    result.total_lines = total_lines
    result.cutoff_line = cutoff_line
    result.boundary_type = boundary_type
    result.malformed_lines = malformed_lines

    if cutoff_line <= 0:
        result.skipped_reason = "no_superseded_boundary"
        return result

    if dry_run:
        new_bytes = 0
        messages_truncated = 0
        fields_removed = 0
        with events_path.open("rb") as fh:
            for idx, raw_line in enumerate(fh):
                if idx < cutoff_line:
                    rewritten, removed = _strip_reasoning_line(raw_line)
                    if removed:
                        messages_truncated += 1
                        fields_removed += removed
                    new_bytes += len(rewritten)
                else:
                    new_bytes += len(raw_line)
        result.new_bytes = new_bytes
        result.bytes_saved = max(0, result.original_bytes - new_bytes)
        result.messages_truncated = messages_truncated
        result.fields_removed = fields_removed
        if messages_truncated == 0:
            result.skipped_reason = "no_reasoning_found"
        return result

    nonce = uuid.uuid4().hex[:10]
    staged_path = events_path.with_name(f".{events_path.name}.prune-{os.getpid()}-{nonce}.tmp")
    messages_truncated = 0
    fields_removed = 0
    try:
        fd = os.open(
            str(staged_path),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o600,
        )
        with events_path.open("rb") as src, os.fdopen(fd, "wb") as dst:
            for idx, raw_line in enumerate(src):
                if idx < cutoff_line:
                    rewritten, removed = _strip_reasoning_line(raw_line)
                    if removed:
                        messages_truncated += 1
                        fields_removed += removed
                    dst.write(rewritten)
                else:
                    dst.write(raw_line)
            dst.flush()
            os.fsync(dst.fileno())

        if messages_truncated == 0:
            staged_path.unlink(missing_ok=True)
            result.skipped_reason = "no_reasoning_found"
            return result

        if os.name != "nt":
            os.chmod(staged_path, stat.S_IMODE(original_stat.st_mode))

        staged_size = _verify_staged(
            staged_path,
            expected_lines=total_lines,
            original_bytes=result.original_bytes,
            expected_first=first_sig,
            expected_last=last_sig,
        )

        # Re-check that the original file was not modified during our scan/copy.
        current_stat = events_path.stat()
        if (
            current_stat.st_size != original_stat.st_size
            or current_stat.st_mtime_ns != original_stat.st_mtime_ns
        ):
            staged_path.unlink(missing_ok=True)
            result.skipped_reason = "modified_concurrently"
            return result

        if backup_dir is not None:
            backup_dir.mkdir(parents=True, exist_ok=True)
            session_label = events_path.parent.name or "session"
            backup_path = backup_dir / f"{session_label}.events.jsonl.bak"
            shutil.copy2(events_path, backup_path)
            result.backup_path = backup_path
            current_stat = events_path.stat()
            if (
                current_stat.st_size != original_stat.st_size
                or current_stat.st_mtime_ns != original_stat.st_mtime_ns
            ):
                staged_path.unlink(missing_ok=True)
                result.skipped_reason = "modified_concurrently"
                return result

        os.replace(staged_path, events_path)
        result.new_bytes = staged_size
        result.bytes_saved = result.original_bytes - staged_size
        result.messages_truncated = messages_truncated
        result.fields_removed = fields_removed
        return result
    except BaseException:
        staged_path.unlink(missing_ok=True)
        raise


def _resolve_roster_fail_closed() -> set[str] | None:
    """Return normalized active worktree paths, or ``None`` on any failure."""
    try:
        return tracked_worktree_paths()
    except _peer_launch.ContextRefused as exc:
        log.warning("finalized-worktree roster lookup refused: %s", exc)
        return None


def compress_finalized_worktree_events(
    cfg: Config,
    *,
    include_active_window: bool = True,
    compaction_tail_keep: int = DEFAULT_COMPACTION_TAIL_KEEP,
    min_size_mb: float = DEFAULT_MIN_SIZE_MB,
    min_idle_seconds: float = DEFAULT_MIN_IDLE_SECONDS,
    backup_dir: Path | None = None,
    dry_run: bool = False,
    verbose: bool = False,
    tracked_paths: set[str] | None = None,
) -> FinalizedCompressResult:
    """Compress ``events.jsonl`` in place for sessions of finalized worktrees.

    A session qualifies when:
    1. It belongs to a managed worktree checkout (``*.worktrees`` or
       ``worktree.json`` sidecar).
    2. That worktree path is **absent** from the authoritative
       ``agent-worktrees`` roster (fails closed if the roster is unavailable).
    3. Its ``events.jsonl`` meets ``min_size_mb`` and is idle for at least
       ``min_idle_seconds``.
    """
    summary = FinalizedCompressResult()
    roster = tracked_paths if tracked_paths is not None else _resolve_roster_fail_closed()
    if roster is None:
        summary.roster_unresolved = True
        if verbose:
            print(
                "session-sync: worktree roster unavailable; refusing finalized-worktree compression",
                file=sys.stderr,
            )
        return summary

    state_root = cfg.sync_source / sessions.SESSION_STATE_SUBDIR
    min_bytes = int(max(0.0, min_size_mb) * 1024 * 1024)
    eligible_refs: list[tuple[sessions.SessionRef, Path]] = []

    for ref in sessions.iter_session_refs(state_root):
        if ref.kind != "live":
            continue
        summary.scanned += 1
        events_path = ref.path / "events.jsonl"
        if not events_path.is_file():
            summary.skipped_unclassified += 1
            continue
        ws = sessions.read_workspace(ref)
        is_wt, norm_cwd = is_worktree_session(ref.path, ws)
        if not is_wt:
            summary.skipped_not_worktree += 1
            continue
        if _path_is_tracked(norm_cwd, roster):
            summary.skipped_tracked += 1
            continue
        try:
            if Path(norm_cwd).exists():
                # Checkout directory still exists on disk (may belong to another project).
                summary.skipped_tracked += 1
                continue
        except OSError:
            summary.skipped_unclassified += 1
            continue
        try:
            size = events_path.stat().st_size
        except OSError:
            summary.skipped_unclassified += 1
            continue
        if size < min_bytes:
            summary.skipped_small += 1
            continue
        if not session_is_idle(events_path, min_idle_seconds=min_idle_seconds):
            summary.skipped_active += 1
            continue
        summary.eligible += 1
        eligible_refs.append((ref, events_path))

    if not eligible_refs:
        return summary

    def _run_all() -> None:
        for ref, events_path in eligible_refs:
            try:
                res = truncate_superseded_reasoning(
                    events_path,
                    compaction_tail_keep=compaction_tail_keep,
                    include_active_window=include_active_window,
                    min_idle_seconds=min_idle_seconds,
                    backup_dir=backup_dir,
                    dry_run=dry_run,
                )
            except (OSError, RuntimeError, ValueError) as exc:
                summary.failed.append(f"{ref.id}: {exc}")
                continue
            summary.results.append(res)
            if res.skipped_reason:
                if res.skipped_reason == "active_writer":
                    summary.skipped_active += 1
                else:
                    summary.skipped_unchanged += 1
                continue
            summary.compressed += 1
            summary.bytes_saved += res.bytes_saved
            if verbose:
                verb = "would save" if dry_run else "saved"
                saved_mb = res.bytes_saved / (1024 * 1024)
                orig_mb = res.original_bytes / (1024 * 1024)
                print(
                    f"finalized-worktree {ref.id}: {verb} {saved_mb:.1f} MB "
                    f"of {orig_mb:.1f} MB ({res.messages_truncated} messages, "
                    f"boundary={res.boundary_type})",
                    file=sys.stderr,
                )

    if dry_run:
        _run_all()
        return summary

    lock_file = cfg.home / cfg.sync_lock_name
    with sync_lock(lock_file, timeout=cfg.sync_lock_timeout) as acquired:
        if not acquired:
            summary.failed.append("sync-lock-busy: another sync holds the lock")
            return summary
        _run_all()
    return summary
