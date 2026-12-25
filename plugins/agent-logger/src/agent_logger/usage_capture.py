"""Scheduled-producer accounting capture, before signatures or cold archival."""

from __future__ import annotations

import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from itertools import chain

from agent_logger.sync.protection import PROTECTED_TARGETS
from agent_logger.sync.publication_directory import publication_directory
from agent_logger.usage_ledger import (
    UsageEvidenceError,
    merge_session_evidence,
    merge_session_evidence_pages,
)
from agent_logger.usage_progress import TranscriptBudget, capture_order, read_transcript_progress
from agent_logger.usage_sqlite import (
    UsageReadError, UsageRowLimitError, UsageStoreMissingError, UsageTimeLimitError,
    iter_sqlite_session_usage_pages, read_sqlite_usage,
)
from agent_logger.usage_transcript import read_transcript_usage

# Enumeration ceiling for session-state directories. Long-lived workstations
# can accumulate >10k live sessions before cold compaction runs. SQLite reads
# execute in CAPTURE_BATCH_SIZE batches (up to ceil(MAX_SESSIONS / 32) queries
# before recursive row/time-limit splitting); MAX_CAPTURE_BYTES bounds
# transcript bytes read per pass and capture_order rotates the starting session.
MAX_SESSIONS = 100_000
CAPTURE_BATCH_SIZE = 32
MAX_CAPTURE_BYTES = 256 * 1024 * 1024
if TYPE_CHECKING:
    from agent_logger.config import Config


@dataclass(frozen=True)
class CaptureResult:
    updated: int = 0
    failures: tuple[str, ...] = ()
    gaps: tuple[str, ...] = ()
    deferred: tuple[str, ...] = ()
    rebuilt: tuple[str, ...] = ()
    missing_transcript_count: int = 0
    row_budget_exceeded_count: int = 0
    time_budget_exceeded_count: int = 0
    missing_store: bool = False
    missing_source: bool = False

    @property
    def complete(self) -> bool:
        return not self.failures and not self.gaps and not self.deferred

    @property
    def budget_exceeded_count(self) -> int:
        return self.row_budget_exceeded_count + self.time_budget_exceeded_count

    @property
    def other_failure_count(self) -> int:
        return max(0, len(self.failures) - self.budget_exceeded_count)

    @property
    def status(self) -> str:
        if self.failures:
            return "failed"
        if self.gaps:
            return "incomplete"
        if self.deferred:
            return "deferred"
        return "ok"


@dataclass(frozen=True)
class SyncAccountingOutcome:
    """Structured outcome of the scheduled sync pass's usage-accounting phase."""

    enabled: bool
    result: CaptureResult

    @property
    def complete(self) -> bool:
        return True if not self.enabled else self.result.complete

    @property
    def failed(self) -> bool:
        return False if not self.enabled else bool(self.result.failures)

    @property
    def status(self) -> str:
        return "disabled" if not self.enabled else self.result.status

    def to_metadata(self) -> dict[str, Any]:
        """Bounded, metadata-only summary safe for ``sync-meta.json``."""
        if not self.enabled:
            return {
                "status": "disabled",
                "complete": True,
                "updated_sessions": 0,
                "deferred_count": 0,
                "missing_transcript_count": 0,
                "missing_store": False,
                "missing_source": False,
                "row_budget_exceeded_count": 0,
                "time_budget_exceeded_count": 0,
                "budget_exceeded_count": 0,
                "failure_count": 0,
                "other_failure_count": 0,
                "gap_count": 0,
                "rebuilt_count": 0,
            }
        r = self.result
        return {
            "status": r.status,
            "complete": r.complete,
            "updated_sessions": r.updated,
            "deferred_count": len(r.deferred),
            "missing_transcript_count": r.missing_transcript_count,
            "missing_store": r.missing_store,
            "missing_source": r.missing_source,
            "row_budget_exceeded_count": r.row_budget_exceeded_count,
            "time_budget_exceeded_count": r.time_budget_exceeded_count,
            "budget_exceeded_count": r.budget_exceeded_count,
            "failure_count": len(r.failures),
            "other_failure_count": r.other_failure_count,
            "gap_count": len(r.gaps),
            "rebuilt_count": len(r.rebuilt),
        }

    def format_summary(self) -> str:
        if not self.enabled:
            return "disabled"
        r = self.result
        parts = [f"updated={r.updated}"]
        if r.deferred:
            parts.append(f"deferred={len(r.deferred)}")
        if r.missing_transcript_count:
            parts.append(f"missing_transcript={r.missing_transcript_count}")
        if r.missing_store:
            parts.append("missing_store=true")
        if r.missing_source:
            parts.append("missing_source=true")
        if r.row_budget_exceeded_count:
            parts.append(f"row_budget_exceeded={r.row_budget_exceeded_count}")
        if r.time_budget_exceeded_count:
            parts.append(f"time_budget_exceeded={r.time_budget_exceeded_count}")
        if r.other_failure_count:
            parts.append(f"other_failures={r.other_failure_count}")
        if r.rebuilt:
            parts.append(f"rebuilt={len(r.rebuilt)}")
        return f"{r.status} ({', '.join(parts)})"


def capture_for_sync_outcome(
    cfg: Config, include: set[str] | None, *, verbose: bool = False,
) -> SyncAccountingOutcome:
    """Run usage-accounting capture and return its structured pass outcome."""
    sync_cfg = cfg.as_dict().get("sync", {})
    enabled = sync_cfg.get("usage_capture", True)
    if type(enabled) is not bool:
        raise ValueError("sync.usage_capture must be a boolean")
    sharded = sync_cfg.get("usage_capture_sharded", False)
    if type(sharded) is not bool:
        raise ValueError("sync.usage_capture_sharded must be a boolean")
    if sharded and cfg.sync_target not in PROTECTED_TARGETS:
        supported = " and ".join(sorted(PROTECTED_TARGETS))
        raise ValueError(
            "sync.usage_capture_sharded is supported only by the "
            f"{supported} targets (configured: {cfg.sync_target})"
        )
    if not enabled:
        return SyncAccountingOutcome(enabled=False, result=CaptureResult())
    accounting = capture_usage(
        cfg.sync_source,
        include,
        cache_root=cfg.home / "transcript-progress",
        allow_sharded=sharded,
    )
    if accounting.updated or verbose:
        print(f"session-sync: preserved usage evidence for {accounting.updated} session(s)")
    for diagnostic in (*accounting.gaps, *accounting.failures):
        print(f"session-sync: accounting incomplete: {diagnostic}", file=sys.stderr)
    for diagnostic in accounting.deferred:
        print(f"session-sync: accounting deferred: {diagnostic}", file=sys.stderr)
    for session_id in accounting.rebuilt:
        print(f"session-sync: accounting cache rebuilt: {session_id}", file=sys.stderr)
    if not accounting.complete and cfg.sync_compact["enabled"]:
        print(
            "session-sync: cold compaction skipped; accounting preservation is incomplete",
            file=sys.stderr,
        )
    return SyncAccountingOutcome(enabled=True, result=accounting)


def capture_for_sync(
    cfg: Config, include: set[str] | None, *, verbose: bool = False,
) -> tuple[bool, bool]:
    """Report producer coverage and return compaction/failure decisions."""
    outcome = capture_for_sync_outcome(cfg, include, verbose=verbose)
    return outcome.complete, outcome.failed


def capture_usage(
    source: Path,
    include: set[str] | None,
    *,
    cache_root: Path | None = None,
    allow_sharded: bool = False,
) -> CaptureResult:
    """Capture only already-admitted live sessions; never mutate rescue inputs."""
    sessions: list[str] = []
    try:
        with publication_directory(source / "session-state", create=False) as root:
            with os.scandir(root.path if root.fd is None else root.fd) as entries:
                scanned = 0
                for entry in entries:
                    scanned += 1
                    if scanned > MAX_SESSIONS:
                        raise UsageEvidenceError("session enumeration limit exceeded")
                    if include is not None and entry.name not in include:
                        continue
                    # Dot-prefixed siblings hold internal locks, not sessions.
                    if entry.name.startswith("."):
                        continue
                    if not stat.S_ISDIR(entry.stat(follow_symlinks=False).st_mode):
                        if entry.is_symlink():
                            raise UsageEvidenceError("redirected session directory refused")
                        continue
                    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", entry.name):
                        raise UsageEvidenceError("invalid session directory identity")
                    sessions.append(entry.name)
    except FileNotFoundError:
        return CaptureResult(gaps=("session-state source is missing",), missing_source=True)
    except (OSError, ValueError) as exc:
        return CaptureResult(failures=(f"session enumeration: {exc}",))
    if not sessions:
        return CaptureResult()
    admitted = sorted(sessions)
    budget = TranscriptBudget(MAX_CAPTURE_BYTES)
    try:
        with capture_order(cache_root, source, admitted, budget) as (ordered, rebuilt):
            result = _combine_results([
                _capture_batch(
                    source,
                    ordered[offset : offset + CAPTURE_BATCH_SIZE],
                    cache_root,
                    budget,
                    allow_sharded=allow_sharded,
                )
                for offset in range(0, len(ordered), CAPTURE_BATCH_SIZE)
            ])
            if rebuilt:
                result = _combine_results([result, CaptureResult(rebuilt=("collection order",))])
            return result
    except (OSError, ValueError) as exc:
        return CaptureResult(failures=(f"accounting collection progress: {exc}",))


def _combine_results(results: list[CaptureResult]) -> CaptureResult:
    return CaptureResult(
        sum(result.updated for result in results),
        tuple(failure for result in results for failure in result.failures),
        tuple(dict.fromkeys(gap for result in results for gap in result.gaps)),
        tuple(item for result in results for item in result.deferred),
        tuple(item for result in results for item in result.rebuilt),
        missing_transcript_count=sum(result.missing_transcript_count for result in results),
        row_budget_exceeded_count=sum(result.row_budget_exceeded_count for result in results),
        time_budget_exceeded_count=sum(result.time_budget_exceeded_count for result in results),
        missing_store=any(result.missing_store for result in results),
        missing_source=any(result.missing_source for result in results),
    )


def _capture_single_oversized_session(
    source: Path,
    session_id: str,
    cache_root: Path | None,
    budget: TranscriptBudget,
    *,
    allow_sharded: bool = True,
) -> CaptureResult:
    """Capture one session exceeding the single-query row budget via bounded pages."""
    session = source / "session-state" / session_id
    gaps: list[str] = []
    deferred: list[str] = []
    rebuilt: list[str] = []
    missing_transcript_count = 0
    try:
        try:
            if cache_root is None:
                transcript = read_transcript_usage(session, session_id)
            else:
                progress = read_transcript_progress(
                    session, session_id, cache_root, total_budget=budget,
                )
                if progress.rebuilt:
                    rebuilt.append(session_id)
                if not progress.complete:
                    deferred.append(
                        f"{session_id}: transcript {progress.reason} "
                        f"({progress.offset}/{progress.size} bytes)"
                    )
                    return CaptureResult(
                        deferred=tuple(deferred),
                        rebuilt=tuple(rebuilt),
                    )
                transcript = progress.records
            transcript_coverage = "captured"
        except FileNotFoundError:
            transcript = []
            transcript_coverage = "missing"
            missing_transcript_count = 1
            gaps.append(f"{session_id}: transcript accounting source is missing")
        pages = chain(
            iter_sqlite_session_usage_pages(source / "session-store.db", session_id),
            (transcript,) if transcript else (),
        )
        updated = int(
            merge_session_evidence_pages(
                session,
                session_id,
                pages,
                coverage={"session-store": "captured", "transcript": transcript_coverage},
                allow_sharded=allow_sharded,
            )
        )
        return CaptureResult(
            updated=updated,
            gaps=tuple(gaps),
            rebuilt=tuple(rebuilt),
            missing_transcript_count=missing_transcript_count,
        )
    except UsageRowLimitError as exc:
        return CaptureResult(
            failures=(f"{session_id}: session-store capture: {exc}",),
            gaps=tuple(gaps),
            rebuilt=tuple(rebuilt),
            missing_transcript_count=missing_transcript_count,
            row_budget_exceeded_count=1,
        )
    except UsageTimeLimitError as exc:
        return CaptureResult(
            failures=(f"{session_id}: session-store capture: {exc}",),
            gaps=tuple(gaps),
            rebuilt=tuple(rebuilt),
            missing_transcript_count=missing_transcript_count,
            time_budget_exceeded_count=1,
        )
    except UsageStoreMissingError:
        gaps.append("session-store accounting source is missing")
        return CaptureResult(
            gaps=tuple(gaps),
            rebuilt=tuple(rebuilt),
            missing_transcript_count=missing_transcript_count,
            missing_store=True,
        )
    except UsageReadError as exc:
        return CaptureResult(
            failures=(f"{session_id}: session-store capture: {exc}",),
            gaps=tuple(gaps),
            rebuilt=tuple(rebuilt),
            missing_transcript_count=missing_transcript_count,
        )
    except (OSError, ValueError) as exc:
        return CaptureResult(
            failures=(f"{session_id}: accounting capture failed: {exc}",),
            gaps=tuple(gaps),
            rebuilt=tuple(rebuilt),
            missing_transcript_count=missing_transcript_count,
        )


def _capture_batch(
    source: Path,
    sessions: list[str],
    cache_root: Path | None,
    budget: TranscriptBudget,
    *,
    allow_sharded: bool = False,
) -> CaptureResult:
    gaps: list[str] = []
    missing_store = False
    split = False
    try:
        stored = read_sqlite_usage(source / "session-store.db", set(sessions))
        store_coverage = "captured"
    except UsageRowLimitError as exc:
        if len(sessions) == 1:
            if allow_sharded:
                return _capture_single_oversized_session(
                    source, sessions[0], cache_root, budget, allow_sharded=True
                )
            return CaptureResult(
                failures=(f"{sessions[0]}: session-store capture: {exc}",),
                row_budget_exceeded_count=1,
            )
        split = True
    except UsageTimeLimitError as exc:
        if len(sessions) == 1:
            return CaptureResult(
                failures=(f"{sessions[0]}: session-store capture: {exc}",),
                time_budget_exceeded_count=1,
            )
        split = True
    except UsageStoreMissingError:
        stored = {}
        store_coverage = "missing"
        missing_store = True
        gaps.append("session-store accounting source is missing")
    except (UsageReadError, OSError) as exc:
        return CaptureResult(failures=(f"session-store capture: {exc}",))
    if split:
        middle = len(sessions) // 2
        return _combine_results([
            _capture_batch(
                source, sessions[:middle], cache_root, budget, allow_sharded=allow_sharded
            ),
            _capture_batch(
                source, sessions[middle:], cache_root, budget, allow_sharded=allow_sharded
            ),
        ])
    failures: list[str] = []
    deferred: list[str] = []
    rebuilt: list[str] = []
    updated = 0
    missing_transcript_count = 0
    for session_id in sessions:
        session = source / "session-state" / session_id
        try:
            try:
                if cache_root is None:
                    transcript = read_transcript_usage(session, session_id)
                else:
                    progress = read_transcript_progress(
                        session, session_id, cache_root, total_budget=budget,
                    )
                    if progress.rebuilt:
                        rebuilt.append(session_id)
                    if not progress.complete:
                        deferred.append(
                            f"{session_id}: transcript {progress.reason} "
                            f"({progress.offset}/{progress.size} bytes)"
                        )
                        continue
                    transcript = progress.records
                transcript_coverage = "captured"
            except FileNotFoundError:
                transcript = []
                transcript_coverage = "missing"
                missing_transcript_count += 1
                gaps.append(f"{session_id}: transcript accounting source is missing")
            records = stored.get(session_id, []) + transcript
            updated += merge_session_evidence(
                session, session_id, records,
                coverage={"session-store": store_coverage, "transcript": transcript_coverage},
                allow_sharded=allow_sharded,
            )
        except (OSError, ValueError) as exc:
            failures.append(f"{session_id}: accounting capture failed: {exc}")
    return CaptureResult(
        updated,
        tuple(failures),
        tuple(gaps),
        tuple(deferred),
        tuple(rebuilt),
        missing_transcript_count=missing_transcript_count,
        missing_store=missing_store,
    )
