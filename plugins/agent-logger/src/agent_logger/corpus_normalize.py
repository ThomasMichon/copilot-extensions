"""Opt-in settled-source corpus layout normalization and append-only audit journal.

:func:`normalize_corpus` defaults to ``apply=False`` (dry-run). When
``apply=True``, every destructive or in-place mutation enforces settled-source
verification, pre/post snapshot race guards, worktree-state preservation,
divergent-conflict protection, and an append-only JSONL normalization journal.
"""

from __future__ import annotations

import json
import os
import shutil
import tarfile
import tempfile
import time
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import suppress
from pathlib import Path
from typing import Any

from agent_logger import sessions
from agent_logger.corpus_audit import (
    _MAX_SIDECAR_BYTES,
    _extract_wrapped_to_dir,
    _file_stamp,
    _hash_live_tree,
    _is_inuse_lock,
    _parse_sidecar_filename,
    _snapshot_tree,
    _tree_is_settled,
    _utcnow_iso,
)
from agent_logger.corpus_audit import CORPUS_AUDIT_SCHEMA as CORPUS_AUDIT_SCHEMA
from agent_logger.corpus_audit import CORPUS_NORMALIZE_SCHEMA as CORPUS_NORMALIZE_SCHEMA
from agent_logger.corpus_audit import CORPUS_SCHEMA_VERSION as CORPUS_SCHEMA_VERSION
from agent_logger.corpus_audit import DEFAULT_JOURNAL_FILENAME as DEFAULT_JOURNAL_FILENAME
from agent_logger.corpus_audit import DEFAULT_MIN_SETTLE_HOURS as DEFAULT_MIN_SETTLE_HOURS
from agent_logger.corpus_audit import EXTRACTABLE_SIDECARS as EXTRACTABLE_SIDECARS
from agent_logger.corpus_audit import KNOWN_HOUSEKEEPING_DIRS as KNOWN_HOUSEKEEPING_DIRS
from agent_logger.corpus_audit import NORMALIZE_ACTIONS as NORMALIZE_ACTIONS
from agent_logger.corpus_audit import audit_corpus as audit_corpus
from agent_logger.sync.worktree_state_preservation import (
    WorktreeStatePreservationError,
    require_disposable_tree,
)

BeforeRetireHook = Callable[[str, Path], None]


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise


def _append_journal(journal_path: Path, entry: dict[str, Any]) -> None:
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, sort_keys=True, ensure_ascii=True) + "\n"
    with journal_path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def _extract_missing_sidecars_apply(archive_path: Path, session_id: str) -> list[str]:
    codec = sessions.codec_for_archive(archive_path)
    store = archive_path.parent
    wanted_names = {
        m for m in EXTRACTABLE_SIDECARS if not (store / f"{session_id}.{m}").is_file()
    }
    if not wanted_names:
        return []
    written: list[str] = []
    for member in sorted(wanted_names):
        data = codec.read_member_bounded(archive_path, member, max_bytes=_MAX_SIDECAR_BYTES)
        if data is None:
            continue
        _atomic_write_bytes(store / f"{session_id}.{member}", data)
        written.append(member)
    return written


def _repack_wrapped_archive_apply(
    archive_path: Path,
    session_id: str,
    *,
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    before_stamp = _file_stamp(archive_path)
    if before_stamp is None:
        return "skipped_missing_or_unsafe", {}

    codec = sessions.codec_for_archive(archive_path)
    stage_root = Path(
        tempfile.mkdtemp(dir=str(archive_path.parent), prefix=f".repack-{session_id}-")
    )
    tmp_archive = archive_path.parent / f".{archive_path.name}.repack.{os.getpid()}.tmp"
    try:
        expected_digests = _extract_wrapped_to_dir(archive_path, session_id, stage_root)
        codec.archive_dir(stage_root, tmp_archive)
        verified_digests = codec.member_digests(tmp_archive)
        if verified_digests != expected_digests:
            return "error_digest_mismatch", {}
        if on_before_retire is not None:
            on_before_retire("repack_wrapped_archive", archive_path)
        after_stamp = _file_stamp(archive_path)
        if after_stamp != before_stamp:
            return "skipped_source_changed", {}
        os.replace(tmp_archive, archive_path)
        sidecars = _extract_missing_sidecars_apply(archive_path, session_id)
        return "applied", {
            "members": len(verified_digests),
            "events_sha256": verified_digests[sessions.EVENTS_MEMBER].sha256,
            "extracted_sidecars": sidecars,
        }
    finally:
        with suppress(OSError):
            if tmp_archive.exists():
                tmp_archive.unlink()
        shutil.rmtree(stage_root, ignore_errors=True)


def _retire_identical_live_overlap_apply(
    live_dir: Path,
    archive_path: Path,
    *,
    now_ns: int,
    min_settle_ns: int,
    ignore_stale_locks: bool,
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    try:
        require_disposable_tree(live_dir)
    except WorktreeStatePreservationError as exc:
        return "skipped_worktree_state_protected", {"reason": str(exc)}

    before_stamps, has_unsafe, locks = _snapshot_tree(live_dir)
    if has_unsafe or not before_stamps:
        return "skipped_unsafe", {}
    settled, settle_reason = _tree_is_settled(
        before_stamps,
        locks,
        now_ns=now_ns,
        min_settle_ns=min_settle_ns,
        ignore_stale_locks=ignore_stale_locks,
    )
    if not settled:
        return "skipped_not_settled", {"reason": settle_reason}

    arc_before_stamp = _file_stamp(archive_path)
    if arc_before_stamp is None:
        return "skipped_archive_missing", {}

    codec = sessions.codec_for_archive(archive_path)
    arc_digests = codec.member_digests(archive_path)
    live_digests = _hash_live_tree(live_dir, before_stamps)
    comparable_live = {
        k: v
        for k, v in live_digests.items()
        if not (ignore_stale_locks and _is_inuse_lock(k))
    }
    if (
        sessions.EVENTS_MEMBER not in comparable_live
        or any(arc_digests.get(k) != v for k, v in comparable_live.items())
    ):
        return "skipped_conflict", {}

    if on_before_retire is not None:
        on_before_retire("retire_identical_live_overlap", live_dir)

    after_stamps, after_unsafe, _ = _snapshot_tree(live_dir)
    arc_after_stamp = _file_stamp(archive_path)
    if after_unsafe or after_stamps != before_stamps or arc_after_stamp != arc_before_stamp:
        return "skipped_source_changed", {}

    shutil.rmtree(live_dir)
    return "applied", {
        "archive_path": str(archive_path),
        "retired_files": len(before_stamps),
        "events_sha256": arc_digests[sessions.EVENTS_MEMBER].sha256,
    }


def _prune_orphan_sidecar_apply(
    sidecar_path: Path,
    *,
    now_ns: int,
    min_settle_ns: int,
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    before_stamp = _file_stamp(sidecar_path)
    if before_stamp is None:
        return "skipped_missing_or_unsafe", {}
    if before_stamp[3] > (now_ns - min_settle_ns):
        return "skipped_not_settled", {"reason": "recently_modified"}
    parsed = _parse_sidecar_filename(sidecar_path.name)
    if parsed is None:
        return "skipped_invalid", {}
    sid, _ = parsed
    if any(
        (sidecar_path.parent / f"{sid}{suf}").is_file()
        for suf in sessions.archive_suffixes()
    ):
        return "skipped_archive_present", {}
    if on_before_retire is not None:
        on_before_retire("prune_orphan_sidecars", sidecar_path)
    if _file_stamp(sidecar_path) != before_stamp:
        return "skipped_source_changed", {}
    sidecar_path.unlink()
    return "applied", {"size": before_stamp[2]}


def _prune_housekeeping_dir_apply(
    target_dir: Path,
    *,
    now_ns: int,
    min_settle_ns: int,
    on_before_retire: BeforeRetireHook | None = None,
) -> tuple[str, dict[str, Any]]:
    if target_dir.name not in KNOWN_HOUSEKEEPING_DIRS:
        return "skipped_not_allowlisted", {}
    try:
        require_disposable_tree(target_dir)
    except WorktreeStatePreservationError as exc:
        return "skipped_worktree_state_protected", {"reason": str(exc)}
    before_stamps, has_unsafe, locks = _snapshot_tree(target_dir)
    if has_unsafe:
        return "skipped_unsafe", {}
    if sessions.EVENTS_MEMBER in before_stamps or "usage-evidence.json" in before_stamps:
        return "skipped_contains_session_evidence", {}
    settled, settle_reason = _tree_is_settled(
        before_stamps,
        locks,
        now_ns=now_ns,
        min_settle_ns=min_settle_ns,
        ignore_stale_locks=True,
    )
    if not settled:
        return "skipped_not_settled", {"reason": settle_reason}
    if on_before_retire is not None:
        on_before_retire("prune_housekeeping_dirs", target_dir)
    after_stamps, after_unsafe, _ = _snapshot_tree(target_dir)
    if after_unsafe or after_stamps != before_stamps:
        return "skipped_source_changed", {}
    shutil.rmtree(target_dir)
    return "applied", {"removed_files": len(before_stamps)}


def normalize_corpus(
    root: Path,
    *,
    apply: bool = False,
    source_filter: str | None = None,
    actions: Iterable[str] | None = None,
    min_settle_hours: float = DEFAULT_MIN_SETTLE_HOURS,
    ignore_stale_locks: bool = False,
    journal_path: Path | None = None,
    now_epoch: float | None = None,
    on_before_retire: BeforeRetireHook | None = None,
) -> dict[str, Any]:
    """Plan (``apply=False``) or execute (``apply=True``) safe corpus normalization."""
    resolved = root.expanduser().resolve()
    selected_actions = set(NORMALIZE_ACTIONS) if actions is None else set(actions)
    unknown = sorted(selected_actions - set(NORMALIZE_ACTIONS))
    if unknown:
        raise ValueError(
            f"unknown normalize actions: {', '.join(unknown)} "
            f"(known: {', '.join(NORMALIZE_ACTIONS)})"
        )

    effective_now = now_epoch if now_epoch is not None else time.time()
    now_ns = int(effective_now * 1_000_000_000)
    min_settle_ns = int(max(0.0, min_settle_hours) * 3600.0 * 1_000_000_000)
    audit = audit_corpus(
        resolved,
        source_filter=source_filter,
        min_settle_hours=min_settle_hours,
        ignore_stale_locks=ignore_stale_locks,
        now_epoch=effective_now,
    )

    effective_journal = (
        journal_path.expanduser().resolve()
        if journal_path is not None
        else (resolved / DEFAULT_JOURNAL_FILENAME)
    )

    operations: list[dict[str, Any]] = []
    outcome_counts: Counter[str] = Counter()

    for finding in audit["findings"]:
        action = finding.get("action")
        if not action or action not in selected_actions:
            continue
        source_key = finding["source_key"]
        session_id = finding.get("session_id")
        target = Path(finding["path"])

        if not apply:
            outcome = "planned" if finding.get("settled", True) else "would_skip_not_settled"
            op = {
                "timestamp": _utcnow_iso(),
                "action": action,
                "source_key": source_key,
                "session_id": session_id,
                "path": str(target),
                "outcome": outcome,
                "details": finding.get("details", {}),
            }
            operations.append(op)
            outcome_counts[outcome] += 1
            continue

        try:
            if action == "extract_missing_sidecars":
                written = _extract_missing_sidecars_apply(target, str(session_id))
                outcome = "applied" if written else "noop"
                details: dict[str, Any] = {"written_sidecars": written}
            elif action == "repack_wrapped_archive":
                outcome, details = _repack_wrapped_archive_apply(
                    target, str(session_id), on_before_retire=on_before_retire
                )
            elif action == "retire_identical_live_overlap":
                arc_path = Path(str((finding.get("details") or {}).get("archive_path") or ""))
                outcome, details = _retire_identical_live_overlap_apply(
                    target,
                    arc_path,
                    now_ns=now_ns,
                    min_settle_ns=min_settle_ns,
                    ignore_stale_locks=ignore_stale_locks,
                    on_before_retire=on_before_retire,
                )
            elif action == "prune_orphan_sidecars":
                outcome, details = _prune_orphan_sidecar_apply(
                    target,
                    now_ns=now_ns,
                    min_settle_ns=min_settle_ns,
                    on_before_retire=on_before_retire,
                )
            elif action == "prune_housekeeping_dirs":
                outcome, details = _prune_housekeeping_dir_apply(
                    target,
                    now_ns=now_ns,
                    min_settle_ns=min_settle_ns,
                    on_before_retire=on_before_retire,
                )
            else:
                outcome, details = "skipped_unknown_action", {}
        except (
            OSError, ValueError, tarfile.TarError, zipfile.BadZipFile, zlib.error, EOFError,
        ) as exc:
            outcome = "error"
            details = {"error": str(exc)}

        op = {
            "timestamp": _utcnow_iso(),
            "action": action,
            "source_key": source_key,
            "session_id": session_id,
            "path": str(target),
            "outcome": outcome,
            "details": details,
        }
        _append_journal(effective_journal, op)
        operations.append(op)
        outcome_counts[outcome] += 1

    return {
        "schema": CORPUS_NORMALIZE_SCHEMA,
        "version": CORPUS_SCHEMA_VERSION,
        "root": str(resolved),
        "mode": "apply" if apply else "dry-run",
        "journal_path": str(effective_journal) if apply else None,
        "min_settle_hours": min_settle_hours,
        "ignore_stale_locks": ignore_stale_locks,
        "selected_actions": sorted(selected_actions),
        "audit_finding_counts": audit["finding_counts"],
        "outcome_counts": dict(sorted(outcome_counts.items())),
        "operations": operations,
        "errors": audit["errors"],
    }
