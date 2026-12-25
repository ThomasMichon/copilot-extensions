"""Result, summary, and segment-staging helpers for offline ``events.jsonl`` chunking."""

from __future__ import annotations

import contextlib
import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_logger.sync.events_chunk_backup import BackupInfo, open_private_binary
from agent_logger.sync.events_chunk_schema import extract_event_id, make_journal_link_line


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


class SegmentStager:
    """Stream original history lines into bounded staged ``events.<n>.jsonl`` segments."""

    def __init__(
        self,
        *,
        resolved_dir: Path,
        session_id: str,
        base_seg_num: int,
        prev_seg_name: str | None,
        prev_last_id: str | None,
        seg_checkpoint_start_bytes: bytes,
        link_ts: str,
        max_chunk_bytes: int,
        tmp_files: list[Path],
    ) -> None:
        self._resolved_dir = resolved_dir
        self._session_id = session_id
        self._current_seg_num = base_seg_num + 1
        self._prev_file_for_seg = prev_seg_name
        self.prev_last_id = prev_last_id
        self._seg_last_id = prev_last_id
        self._seg_checkpoint_start_bytes = seg_checkpoint_start_bytes
        self._link_ts = link_ts
        self._max_chunk_bytes = max_chunk_bytes
        self._tmp_files = tmp_files
        self.committed: list[tuple[Path, Path, SegmentInfo]] = []

        self._fh: Any = None
        self._tmp: Path | None = None
        self._final: Path | None = None
        self._bytes = 0
        self._orig_lines = 0
        self._total_lines = 0
        self._last_raw: bytes | None = None

    def _open_new(self) -> None:
        seg_name = f"events.{self._current_seg_num}.jsonl"
        self._final = self._resolved_dir / seg_name
        self._tmp = self._resolved_dir / f".{seg_name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
        self._tmp_files.append(self._tmp)
        self._fh = open_private_binary(self._tmp)
        self._bytes = 0
        self._orig_lines = 0
        self._total_lines = 0
        self._last_raw = None
        if self._current_seg_num >= 2:
            if self._prev_file_for_seg is None:
                raise RuntimeError("missing predecessor segment name for chained segment")
            link_bytes = make_journal_link_line(
                session_id=self._session_id,
                previous_file=self._prev_file_for_seg,
                parent_id=self.prev_last_id,
                timestamp=self._link_ts,
            )
            self._fh.write(link_bytes)
            self._fh.write(self._seg_checkpoint_start_bytes)
            self._bytes += len(link_bytes) + len(self._seg_checkpoint_start_bytes)
            self._total_lines += 2

    def write_record(self, raw: bytes) -> None:
        if self._fh is None:
            self._open_new()
        elif self._orig_lines > 0 and (self._bytes + len(raw)) > self._max_chunk_bytes:
            self.finish_current()
            self._open_new()
        if (self._bytes + len(raw)) > self._max_chunk_bytes:
            raise RuntimeError(
                f"segment {self._current_seg_num} would exceed max_chunk_bytes "
                f"({self._bytes + len(raw)} > {self._max_chunk_bytes})"
            )
        if self._fh is None:
            raise RuntimeError("segment writer handle is not open")
        self._fh.write(raw)
        self._bytes += len(raw)
        self._orig_lines += 1
        self._total_lines += 1
        self._last_raw = raw

    def finish_current(self) -> None:
        if self._fh is None:
            return
        self._fh.flush()
        os.fsync(self._fh.fileno())
        self._fh.close()
        if self._tmp is None or self._final is None:
            raise RuntimeError("segment staging paths missing on close")
        extracted = extract_event_id(self._last_raw)
        if extracted:
            self._seg_last_id = extracted
        info = SegmentInfo(
            name=self._final.name,
            bytes=self._bytes,
            original_lines=self._orig_lines,
            total_lines=self._total_lines,
            previous_file=self._prev_file_for_seg if self._current_seg_num >= 2 else None,
        )
        self.committed.append((self._tmp, self._final, info))
        self._prev_file_for_seg = self._final.name
        self.prev_last_id = self._seg_last_id
        self._current_seg_num += 1
        self._fh = None
        self._tmp = None
        self._final = None
        self._last_raw = None

    def close_quietly(self) -> None:
        if self._fh is not None:
            with contextlib.suppress(OSError):
                self._fh.close()
            self._fh = None
