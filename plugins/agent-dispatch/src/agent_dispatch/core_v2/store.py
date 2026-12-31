"""Minimal SQLite task store for ``agent-dispatch`` internal v2 (V2-6).

Owns local atomic claims/leases, append-only ``task_events``, ``task_inbox``
(card/steer), and ``task_attachments(task_id, bridge_session_id, worktree_id)``.
Active-work deduplication on ``(repo, dedup_key)`` is strictly separated from
bounded request-idempotency records so recurring tasks release ``dedup_key``
after terminal or unverified completion while duplicate HTTP/CLI retries still
converge. Opening an existing ``agent-dispatch`` SQLite database that already
contains historical reused ``dedup_key`` rows preserves every row without
rejection.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from ..queue_writer_epoch import QueueWriterEpoch, WriterEpochRefused
from .admission import (
    _cohort_revision_active_conn,
    has_table,
    no_active_legacy_reservation_sql,
    no_governed_relationship_sql,
    normalized_machine_pin,
    or_active_legacy_reservation_sql,
    row_machine_matches,
    task_row_claim_rejected,
)

from .models import (
    ACTIVE_DEDUP_STATUSES,
    CONCLUDED_STATUSES,
    HELD_STATUSES,
    TERMINAL_STATUSES,
    AttachmentV2,
    CloseoutOutcome,
    CreateTaskOutcome,
    DedupConflictError,
    IdempotencyConflictError,
    InboxEntryV2,
    LeaseOwnershipError,
    TaskEventV2,
    TaskRecordV2,
    TaskStatusV2,
    TaskStoreError,
    WakeOrUpdateOutcome,
    build_label_filter_sql,
    normalize_labels,
    parse_json_dict,
    parse_json_int_tuple,
    parse_json_str_tuple,
    parse_optional_json_dict,
    payload_hash,
)
from .schema import migrate_core_v2_schema
from .store_attachments import _StoreAttachmentsMixin
from .store_cleanups import _StoreCleanupsMixin
from .store_lifecycle import _StoreLifecycleMixin
from .store_reclaim import _StoreReclaimMixin
from .store_refresh import _StoreRefreshMixin
from .store_rounds import _StoreRoundsMixin
from .store_writer_epoch import StoreWriterEpoch

__all__ = [
    "ACTIVE_DEDUP_STATUSES",
    "CONCLUDED_STATUSES",
    "HELD_STATUSES",
    "TERMINAL_STATUSES",
    "AttachmentV2",
    "CloseoutOutcome",
    "CreateTaskOutcome",
    "DedupConflictError",
    "IdempotencyConflictError",
    "InboxEntryV2",
    "LeaseOwnershipError",
    "TaskEventV2",
    "TaskRecordV2",
    "TaskStatusV2",
    "TaskStoreError",
    "TaskStoreV2",
    "WakeOrUpdateOutcome",
]


_TASK_SELECT_COLS = (
    "id, repo, dedup_key, status, prompt, payload, result, target, "
    "owner, lease_until, require_verification, attempt, created_at, updated_at, "
    "not_before, pending_dedup_key, pending_worktree_id, pending_launch_attempted, "
    "pending_launch_prompt, pending_launch_copilot_args, pending_launch_worktree_dir, "
    "failure_count, execution_project, execution_key, "
    "title, labels, source, exclusive_key, evaluator_ref, suspended_at, round_started_at, "
    "suspend_reason, claimed_at, pending_delivery_key, pending_delivery_prompt, "
    "pending_delivery_inbox_ids, parked_at, recovery_prompt, resume_started_at, "
    "pickup_confirmed_at, target_machine, pending_closeout_delivery_key, "
    "pending_closeout_delivery_prompt, pending_closeout_delivery_inbox_ids, hold_reason, monitor_kind"
)
_UNSET = object()


class TaskStoreV2(
    _StoreRefreshMixin, _StoreReclaimMixin,
    _StoreRoundsMixin, _StoreLifecycleMixin,
    _StoreCleanupsMixin, _StoreAttachmentsMixin,
):
    """Thread-safe SQLite store implementing ``agent-dispatch`` core_v2."""

    def __init__(self, db_path: Path | str, *, writer_epoch: QueueWriterEpoch | None = None) -> None:
        self._db_path = Path(db_path)
        self._writer_scope: StoreWriterEpoch | None = None
        if writer_epoch is None:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            if sys.platform != "win32":
                if not self._db_path.exists():
                    fd = os.open(self._db_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                    os.close(fd)
                else:
                    os.chmod(self._db_path, 0o600)
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{self._db_path}{suffix}")
                    if sidecar.exists():
                        os.chmod(sidecar, 0o600)
            self._lock: AbstractContextManager[object] = threading.RLock()
            self._conn = sqlite3.connect(
                str(self._db_path), isolation_level=None, check_same_thread=False,
            )
        else:
            if writer_epoch.database != self._db_path.absolute():
                raise WriterEpochRefused("supervisor database does not match the selected writer epoch")
            self._writer_scope = StoreWriterEpoch(writer_epoch)
            self._lock = self._writer_scope
            self._conn = self._writer_scope.connection
        try:
            with self._lock:
                self._initialize()
        except BaseException:
            self.close()
            raise

    def _initialize(self) -> None:
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        for _attempt in range(10):
            try:
                self._conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or _attempt == 9:
                    raise
                time.sleep(0.05 * (_attempt + 1))
        self._conn.execute("PRAGMA synchronous=NORMAL")
        with self._lock:
            migrate_core_v2_schema(self._conn)
            att_cols = {
                str(r["name"]) for r in self._conn.execute("PRAGMA table_info(task_attachments)")
            }
            self._attachments_has_legacy_session_id = "session_id" in att_cols
            task_cols = {
                str(r["name"]) for r in self._conn.execute("PRAGMA table_info(tasks)")
            }
            self._legacy_task_cols: frozenset[str] = frozenset(
                task_cols
                & {"owner_session_id", "attempts", "lease_expires_at", "generation", "completed_by"}
            )
            self._admission_cols: frozenset[str] = frozenset(
                task_cols
                & {
                    "hold_reason",
                    "awaiting_steer",
                    "kind",
                    "execution_mode",
                    "requires",
                    "excludes",
                    "target_worktree",
                    "target_session_id",
                }
            )
            self._has_relevance_closeouts_table = (
                self._conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'task_relevance_closeouts' LIMIT 1"
                ).fetchone()
                is not None
            )
        if self._writer_scope is None and sys.platform != "win32":
            for path_item in (
                self._db_path,
                Path(f"{self._db_path}-wal"),
                Path(f"{self._db_path}-shm"),
            ):
                if path_item.exists():
                    os.chmod(path_item, 0o600)

    def close(self) -> None:
        if self._writer_scope is not None:
            self._writer_scope.close()
            return
        with self._lock:
            self._conn.close()

    def _sync_legacy_task_fields_locked(
        self,
        task_id: str,
        *,
        owner_session_id: object = _UNSET,
        attempts: object = _UNSET,
        lease_expires_at: object = _UNSET,
        completed_by: object = _UNSET,
        bump_generation: bool = False,
    ) -> None:
        """Mirror core_v2 state onto optional legacy coordinator columns when sharing tasks.db."""
        if not self._legacy_task_cols:
            return
        clauses: list[str] = []
        params: list[Any] = []
        if owner_session_id is not _UNSET and "owner_session_id" in self._legacy_task_cols:
            clauses.append("owner_session_id = ?")
            params.append(owner_session_id)
        if attempts is not _UNSET and "attempts" in self._legacy_task_cols:
            clauses.append("attempts = ?")
            params.append(attempts)
        if lease_expires_at is not _UNSET and "lease_expires_at" in self._legacy_task_cols:
            clauses.append("lease_expires_at = ?")
            params.append(lease_expires_at)
        if completed_by is not _UNSET and "completed_by" in self._legacy_task_cols:
            clauses.append("completed_by = ?")
            params.append(completed_by)
        if bump_generation and "generation" in self._legacy_task_cols:
            clauses.append("generation = COALESCE(generation, 0) + 1")
        if clauses:
            params.append(task_id)
            self._conn.execute(
                f"UPDATE tasks SET {', '.join(clauses)} WHERE id = ?",  # noqa: S608
                params,
            )

    def _row_to_task(self, row: sqlite3.Row) -> TaskRecordV2:
        try:
            status = TaskStatusV2(str(row["status"]))
        except ValueError:
            status = TaskStatusV2.QUEUED
        return TaskRecordV2(
            id=str(row["id"]),
            repo=str(row["repo"] or "(legacy)"),
            dedup_key=str(row["dedup_key"]) if row["dedup_key"] is not None else None,
            status=status,
            prompt=str(row["prompt"] or ""),
            payload=parse_json_dict(row["payload"]),
            result=parse_optional_json_dict(row["result"]),
            target=str(row["target"]) if row["target"] is not None else None,
            owner=str(row["owner"]) if row["owner"] is not None else None,
            lease_until=float(row["lease_until"]) if row["lease_until"] is not None else None,
            require_verification=bool(row["require_verification"]),
            attempt=int(row["attempt"] or 0),
            created_at=float(row["created_at"] or 0.0),
            updated_at=float(row["updated_at"] or 0.0),
            not_before=(
                float(row["not_before"])
                if row["not_before"] is not None and float(row["not_before"]) > 0.0
                else None
            ),
            pending_dedup_key=(
                str(row["pending_dedup_key"]) if row["pending_dedup_key"] is not None else None
            ),
            pending_worktree_id=(
                str(row["pending_worktree_id"]) if row["pending_worktree_id"] is not None else None
            ),
            pending_launch_attempted=bool(row["pending_launch_attempted"]),
            pending_launch_prompt=str(row["pending_launch_prompt"]) if row["pending_launch_prompt"] is not None else None,
            pending_launch_copilot_args=(
                parse_json_str_tuple(row["pending_launch_copilot_args"]) if row["pending_launch_copilot_args"] is not None else None
            ),
            pending_launch_worktree_dir=str(row["pending_launch_worktree_dir"]) if row["pending_launch_worktree_dir"] is not None else None,
            failure_count=int(row["failure_count"] or 0),
            execution_project=str(row["execution_project"]) if row["execution_project"] is not None else None,
            execution_key=str(row["execution_key"]) if row["execution_key"] is not None else None,
            title=str(row["title"] or ""),
            labels=parse_json_str_tuple(row["labels"]),
            source=str(row["source"]) if row["source"] is not None else None,
            exclusive_key=(
                str(row["exclusive_key"]) if row["exclusive_key"] is not None else None
            ),
            evaluator_ref=(
                str(row["evaluator_ref"]) if row["evaluator_ref"] is not None else None
            ),
            suspended_at=(
                float(row["suspended_at"]) if row["suspended_at"] is not None else None
            ),
            round_started_at=(
                float(row["round_started_at"]) if row["round_started_at"] is not None else None
            ),
            suspend_reason=(
                str(row["suspend_reason"]) if row["suspend_reason"] is not None else None
            ),
            claimed_at=(
                float(row["claimed_at"]) if row["claimed_at"] is not None else None
            ),
            pending_delivery_key=(
                str(row["pending_delivery_key"])
                if row["pending_delivery_key"] is not None
                else None
            ),
            pending_delivery_prompt=(
                str(row["pending_delivery_prompt"])
                if row["pending_delivery_prompt"] is not None
                else None
            ),
            pending_delivery_inbox_ids=parse_json_int_tuple(row["pending_delivery_inbox_ids"]),
            parked_at=(
                float(row["parked_at"]) if row["parked_at"] is not None else None
            ),
            recovery_prompt=(
                str(row["recovery_prompt"]) if row["recovery_prompt"] is not None else None
            ),
            resume_started_at=(
                float(row["resume_started_at"]) if row["resume_started_at"] is not None else None
            ),
            pickup_confirmed_at=(
                float(row["pickup_confirmed_at"]) if row["pickup_confirmed_at"] is not None else None
            ),
            target_machine=normalized_machine_pin(row["target_machine"]),
            pending_closeout_delivery_key=(
                str(row["pending_closeout_delivery_key"])
                if row["pending_closeout_delivery_key"] is not None
                else None
            ),
            pending_closeout_delivery_prompt=(
                str(row["pending_closeout_delivery_prompt"])
                if row["pending_closeout_delivery_prompt"] is not None
                else None
            ),
            pending_closeout_delivery_inbox_ids=parse_json_int_tuple(
                row["pending_closeout_delivery_inbox_ids"]
            ),
            hold_reason=str(row["hold_reason"]) if row["hold_reason"] is not None else None,
            monitor_kind=str(row["monitor_kind"]) if row["monitor_kind"] is not None else None,
        )

    def _select_task(self, task_id: str) -> TaskRecordV2 | None:
        row = self._conn.execute(
            f"SELECT {_TASK_SELECT_COLS} FROM tasks WHERE id = ?",  # noqa: S608
            (task_id,),
        ).fetchone()
        return self._row_to_task(row) if row is not None else None

    def _audit(
        self,
        task_id: str,
        *,
        ts: float,
        from_status: str | None,
        to_status: str,
        worker: str | None = None,
        note: str | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO task_events (task_id, ts, from_status, to_status, worker, note) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, ts, from_status, to_status, worker, note),
        )

    def _find_active_dedup_occupant(self, repo: str, dedup_key: str) -> TaskRecordV2 | None:
        rows = self._conn.execute(
            f"SELECT {_TASK_SELECT_COLS} "  # noqa: S608
            "FROM tasks WHERE repo = ? AND dedup_key = ? AND ("
            "  status IN ('proposed','queued','claimed','started','suspended') "
            "  OR (status = 'submitted' AND require_verification = 1)"
            ")",
            (repo, dedup_key),
        ).fetchall()
        if len(rows) > 1:
            ids = sorted(str(r["id"]) for r in rows)
            raise DedupConflictError(
                f"Multiple active tasks occupy ({repo!r}, {dedup_key!r}): {ids}"
            )
        return self._row_to_task(rows[0]) if rows else None

    def find_active_by_dedup_key(self, repo: str, dedup_key: str) -> TaskRecordV2 | None:
        """Return the active dedup occupant for ``(repo, dedup_key)`` if one exists."""
        with self._lock:
            return self._find_active_dedup_occupant(repo, dedup_key)

    def create_task(
        self,
        *,
        repo: str,
        prompt: str,
        dedup_key: str | None = None,
        request_id: str | None = None,
        payload: Mapping[str, Any] | None = None,
        target: str | None = None,
        target_machine: str | None = None,
        require_verification: bool = False,
        status: TaskStatusV2 = TaskStatusV2.QUEUED,
        title: str = "",
        labels: Sequence[str] | None = None,
        source: str | None = None,
        exclusive_key: str | None = None,
        evaluator_ref: str | None = None,
        now: float | None = None,
    ) -> CreateTaskOutcome:
        """Create a task with distinct request-idempotency and active-work deduplication."""
        if not repo or not repo.strip():
            raise ValueError("repo must be a non-empty string")
        if status not in (TaskStatusV2.PROPOSED, TaskStatusV2.QUEUED):
            raise ValueError(f"initial task status must be proposed or queued, got {status.value!r}")
        ts = time.time() if now is None else float(now)
        payload_dict = dict(payload or {})
        norm_labels = normalize_labels(labels)
        norm_target_machine = normalized_machine_pin(target_machine)
        hash_payload: dict[str, Any] = {
            "repo": repo,
            "prompt": prompt,
            "dedup_key": dedup_key,
            "payload": payload_dict,
            "target": target,
            "require_verification": bool(require_verification),
            "status": status.value,
        }
        if title:
            hash_payload["title"] = title
        if norm_labels:
            hash_payload["labels"] = list(norm_labels)
        if source is not None:
            hash_payload["source"] = source
        if exclusive_key is not None:
            hash_payload["exclusive_key"] = exclusive_key
        if evaluator_ref is not None:
            hash_payload["evaluator_ref"] = evaluator_ref
        if norm_target_machine is not None:
            hash_payload["target_machine"] = norm_target_machine
        req_hash = payload_hash(hash_payload)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if request_id is not None:
                    idem = self._conn.execute(
                        "SELECT payload_hash, task_id FROM v2_request_idempotency "
                        "WHERE scope = 'create' AND request_id = ?",
                        (request_id,),
                    ).fetchone()
                    if idem is not None:
                        if str(idem["payload_hash"]) != req_hash:
                            raise IdempotencyConflictError(
                                f"request_id {request_id!r} already used with a different payload"
                            )
                        existing = self._select_task(str(idem["task_id"]))
                        if existing is None:
                            raise TaskStoreError(
                                f"idempotency record for {request_id!r} references missing task"
                            )
                        self._conn.execute("COMMIT")
                        return CreateTaskOutcome(
                            task=existing,
                            created=False,
                            deduplicated_by="request_idempotency",
                        )

                if dedup_key is not None:
                    occupant = self._find_active_dedup_occupant(repo, dedup_key)
                    if occupant is not None:
                        if request_id is not None:
                            self._conn.execute(
                                "INSERT INTO v2_request_idempotency "
                                "(scope, request_id, payload_hash, task_id, response_json, created_at) "
                                "VALUES ('create', ?, ?, ?, '{}', ?)",
                                (request_id, req_hash, occupant.id, ts),
                            )
                        self._conn.execute("COMMIT")
                        return CreateTaskOutcome(
                            task=occupant,
                            created=False,
                            deduplicated_by="active_work",
                        )

                task_id = uuid.uuid4().hex
                payload_json = json.dumps(payload_dict, sort_keys=True, separators=(",", ":"))
                labels_json = json.dumps(list(norm_labels), separators=(",", ":"))
                norm_machine = normalized_machine_pin(target_machine)
                self._conn.execute(
                    "INSERT INTO tasks ("
                    "  id, repo, dedup_key, status, prompt, payload, result, target, "
                    "  owner, lease_until, require_verification, attempt, created_at, updated_at, "
                    "  title, labels, source, exclusive_key, evaluator_ref, "
                    "  core_v2_managed, target_machine"
                    ") VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL, NULL, ?, 0, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
                    (
                        task_id,
                        repo,
                        dedup_key,
                        status.value,
                        prompt,
                        payload_json,
                        target,
                        1 if require_verification else 0,
                        ts,
                        ts,
                        title,
                        labels_json,
                        source,
                        exclusive_key,
                        evaluator_ref,
                        norm_machine,
                    ),
                )
                self._audit(task_id, ts=ts, from_status=None, to_status=status.value, note="create")
                if request_id is not None:
                    self._conn.execute(
                        "INSERT INTO v2_request_idempotency "
                        "(scope, request_id, payload_hash, task_id, response_json, created_at) "
                        "VALUES ('create', ?, ?, ?, '{}', ?)",
                        (request_id, req_hash, task_id, ts),
                    )
                created_task = self._select_task(task_id)
                self._conn.execute("COMMIT")
                if created_task is None:
                    raise TaskStoreError(f"newly created task {task_id!r} not found")
                return CreateTaskOutcome(task=created_task, created=True, deduplicated_by=None)
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def prune_request_idempotency(
        self,
        *,
        max_age_seconds: float,
        now: float | None = None,
    ) -> int:
        """Remove expired request-idempotency rows without modifying task history."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(0.0, float(max_age_seconds))
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM v2_request_idempotency WHERE created_at < ?",
                (cutoff,),
            )
            return int(cur.rowcount)

    def get_task(self, task_id: str) -> TaskRecordV2 | None:
        with self._lock:
            return self._select_task(task_id)

    def list_tasks(
        self,
        *,
        repo: str | None = None,
        status: TaskStatusV2 | None = None,
        target: str | None = None,
        labels: Sequence[str] | None = None, reject_labels: Sequence[str] | None = None,
        limit: int = 100,
    ) -> list[TaskRecordV2]:
        status_val = status.value if status is not None else None
        label_sql, label_params = build_label_filter_sql(labels, reject_labels=reject_labels, table_alias="tasks")
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_TASK_SELECT_COLS} "  # noqa: S608
                "FROM tasks "
                "WHERE (? IS NULL OR repo = ?) "
                "AND (? IS NULL OR status = ?) "
                "AND (? IS NULL OR target = ?) "
                f"{label_sql} "
                "ORDER BY created_at ASC, id ASC LIMIT ?",
                (repo, repo, status_val, status_val, target, target, *label_params, max(1, int(limit))),
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def claim_next(
        self,
        worker: str,
        *,
        repo: str | None = None,
        target: str | None = None,
        default_target: str | None = None,
        machine: str | None = None,
        labels: Sequence[str] | None = None, reject_labels: Sequence[str] | None = None,
        lease_seconds: float = 900.0,
        pending_only: bool = False,
        only_v2_managed: bool = False,
        exclude_pending_cleanups: bool = False,
        allow_retired_cohort: bool = False,
        task_filter: Callable[[sqlite3.Row], bool] | None = None,
        now: float | None = None,
    ) -> TaskRecordV2 | None:
        """Atomically claim the oldest eligible queued task (honoring ``not_before``, labels, exclusive_key)."""
        ts = time.time() if now is None else float(now)
        lease_until = ts + max(1.0, float(lease_seconds))
        pending_clause = (
            "AND ("
            "  (pending_dedup_key IS NOT NULL AND pending_launch_attempted = 1) "
            "  OR (parked_at IS NULL AND EXISTS ("
            "    SELECT 1 FROM task_attachments a "
            "    WHERE a.task_id = tasks.id AND a.detached_at IS NULL"
            "  ))"
            ") "
            if pending_only
            else ""
        )
        cleanup_clause = (
            "AND NOT EXISTS ("
            "  SELECT 1 FROM v2_session_cleanups sc "
            "  WHERE sc.task_id = tasks.id AND sc.blocks_claim = 1"
            ") "
            if exclude_pending_cleanups
            else ""
        )
        label_sql, label_params = build_label_filter_sql(labels, reject_labels=reject_labels, allow_owner=worker, owner_requires_attachment=not pending_only, table_alias="tasks")
        snap_fn = getattr(task_filter, "snapshot", None)
        effective_filter = snap_fn() if callable(snap_fn) else task_filter
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cohort_active = False if allow_retired_cohort else _cohort_revision_active_conn(self._conn)
                cur_task_cols = {
                    str(r["name"]) for r in self._conn.execute("PRAGMA table_info(tasks)")
                }
                admission_clauses: list[str] = [
                    "AND NOT (COALESCE(core_v2_managed, 0) = 0 AND EXISTS ("
                    "  SELECT 1 FROM task_attachments a "
                    "  WHERE a.task_id = tasks.id AND a.detached_at IS NULL"
                    ")) ",
                    no_active_legacy_reservation_sql(self._conn, "tasks"),
                    no_governed_relationship_sql(self._conn, "tasks"),
                ]
                if only_v2_managed:
                    admission_clauses.append("AND COALESCE(core_v2_managed, 0) = 1 ")
                if "hold_reason" in cur_task_cols:
                    admission_clauses.append("AND hold_reason IS NULL ")
                if "awaiting_steer" in cur_task_cols:
                    admission_clauses.append("AND COALESCE(awaiting_steer, 0) = 0 ")
                if "kind" in cur_task_cols:
                    admission_clauses.append("AND COALESCE(kind, 'finite') = 'finite' ")
                if "execution_mode" in cur_task_cols:
                    admission_clauses.append(
                        "AND COALESCE(execution_mode, 'legacy') IN ('legacy', 'delegated') "
                    )
                if "target_worktree" in cur_task_cols:
                    admission_clauses.append(
                        "AND (target_worktree IS NULL OR target_worktree = '') "
                    )
                if "target_session_id" in cur_task_cols:
                    admission_clauses.append(
                        "AND (target_session_id IS NULL OR target_session_id = '') "
                    )
                if has_table(self._conn, "task_relevance_closeouts"):
                    admission_clauses.append(
                        "AND (EXISTS ("
                        "  SELECT 1 FROM task_attachments a "
                        "  WHERE a.task_id = tasks.id AND a.detached_at IS NULL"
                        ") OR (COALESCE(core_v2_managed, 0) = 1 AND ("
                        "  recovery_prompt IS NOT NULL "
                        "  OR EXISTS (SELECT 1 FROM task_inbox ti "
                        "    WHERE ti.task_id = tasks.id AND ti.kind = 'closeout')"
                        ")) OR NOT EXISTS ("
                        "  SELECT 1 FROM task_relevance_closeouts rc "
                        "  WHERE rc.task_id = tasks.id AND rc.acknowledgement IS NULL"
                        ")) "
                    )
                admission_sql = "".join(admission_clauses)
                extra_cols = [
                    col
                    for col in ("producer_fence", "producer_request_hash", "kind", "requires", "excludes")
                    if col in cur_task_cols
                ]
                select_cols = (
                    "id, status, repo, target, source, labels, attempt, pending_dedup_key, target_machine"
                    + (f", {', '.join(extra_cols)}" if extra_cols else "")
                )
                cursor = self._conn.execute(
                    f"SELECT {select_cols} FROM tasks "  # noqa: S608
                    "WHERE status = 'queued' "
                    "AND (not_before IS NULL OR not_before <= ?) "
                    "AND (? IS NULL OR repo = ?) "
                    "AND (? IS NULL OR target IS NULL OR target = ?) "
                    f"{cleanup_clause}"
                    f"{admission_sql}"
                    "AND (exclusive_key IS NULL OR NOT EXISTS ("
                    "  SELECT 1 FROM tasks other "
                    "  WHERE other.id != tasks.id "
                    "    AND other.exclusive_key = tasks.exclusive_key "
                    "    AND ("
                    "      other.status IN ('claimed', 'started') "
                    "      OR (other.status = 'queued' AND other.pending_dedup_key IS NOT NULL "
                    "          AND other.pending_launch_attempted = 1) "
                    "      OR (other.status IN ('suspended', 'queued') AND other.parked_at IS NULL "
                    "          AND EXISTS ("
                    "            SELECT 1 FROM task_attachments a "
                    "            WHERE a.task_id = other.id AND a.detached_at IS NULL"
                    "          )) "
                    "      OR (other.status = 'submitted' AND other.require_verification = 1 "
                    "          AND EXISTS ("
                    "            SELECT 1 FROM task_attachments a "
                    "            WHERE a.task_id = other.id AND a.detached_at IS NULL"
                    "          )) "
                    "      OR EXISTS ("
                    "        SELECT 1 FROM v2_session_cleanups sc "
                    "        WHERE sc.task_id = other.id AND sc.blocks_claim = 1"
                    "      )"
                    "      OR (other.status IN ('queued','claimed','started','suspended') "
                    "AND EXISTS (SELECT 1 FROM task_attachments a WHERE a.task_id = other.id AND a.detached_at IS NULL) "
                    "AND EXISTS (SELECT 1 FROM v2_task_refresh_requests rr WHERE rr.task_id = other.id AND rr.phase IN ('nudge_pending','nudge_sent','awaiting_park','syncing_worktree','resuming')))"
                    f"{or_active_legacy_reservation_sql(self._conn, 'other')}"
                    "    )"
                    ")) "
                    f"{pending_clause}"
                    f"{label_sql} "
                    "ORDER BY created_at ASC, id ASC",
                    (ts, repo, repo, target, target, *label_params),
                )
                row: sqlite3.Row | None = None
                try:
                    while True:
                        batch = cursor.fetchmany(16)
                        if not batch:
                            break
                        for candidate in batch:
                            if not task_row_claim_rejected(
                                self._conn,
                                candidate,
                                machine=machine,
                                repo=repo,
                                task_filter=effective_filter,
                                cohort_active=cohort_active,
                            ):
                                row = candidate
                                break
                        if row is not None:
                            break
                finally:
                    cursor.close()
                if row is None:
                    self._conn.execute("COMMIT")
                    return None
                task_id = str(row["id"])
                next_attempt = int(row["attempt"] or 0) + 1
                existing_key = row["pending_dedup_key"]
                dedup_key = (
                    str(existing_key)
                    if isinstance(existing_key, str) and existing_key
                    else f"dispatch:{task_id}:attempt:{next_attempt}"
                )
                self._conn.execute(
                    "UPDATE tasks SET status = 'claimed', owner = ?, lease_until = ?, "
                    "claimed_at = ?, resume_started_at = COALESCE(resume_started_at, ?), "
                    "attempt = ?, pending_dedup_key = ?, execution_key = ?, "
                    "target = COALESCE(target, ?), not_before = 0.0, core_v2_managed = 1, "
                    "updated_at = ? WHERE id = ?",
                    (
                        worker,
                        lease_until,
                        ts,
                        ts,
                        next_attempt,
                        dedup_key,
                        dedup_key,
                        target if target is not None else default_target,
                        ts,
                        task_id,
                    ),
                )
                has_active_att = (
                    self._conn.execute(
                        "SELECT 1 FROM task_attachments "
                        "WHERE task_id = ? AND detached_at IS NULL LIMIT 1",
                        (task_id,),
                    ).fetchone()
                    is not None
                )
                if not has_active_att:
                    self._conn.execute(
                        "UPDATE tasks SET prompt = COALESCE(recovery_prompt, prompt), "
                        "recovery_prompt = NULL WHERE id = ? AND recovery_prompt IS NOT NULL",
                        (task_id,),
                    )
                self._sync_legacy_task_fields_locked(
                    task_id,
                    attempts=next_attempt,
                    lease_expires_at=lease_until,
                    bump_generation=not has_active_att,
                )
                self._audit(
                    task_id,
                    ts=ts,
                    from_status=TaskStatusV2.QUEUED.value,
                    to_status=TaskStatusV2.CLAIMED.value,
                    worker=worker,
                    note="claim",
                )
                claimed = self._select_task(task_id)
                self._conn.execute("COMMIT")
                return claimed
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def adopt_or_renew_lease(
        self,
        task_id: str,
        worker: str,
        *,
        lease_seconds: float = 900.0,
        expected_attempt: int | None = None,
        expected_owner: str | None = None,
        expected_attachment_id: int | None = None,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Renew a held lease or adopt an expired held lease for a verified live session."""
        ts = time.time() if now is None else float(now)
        lease_until = ts + max(1.0, float(lease_seconds))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                task = self._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if task.status not in HELD_STATUSES:
                    raise TaskStoreError(
                        f"Cannot adopt/renew task {task_id!r} in status {task.status.value!r}"
                    )
                if expected_attempt is not None and task.attempt != expected_attempt:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} attempt changed ({task.attempt} != {expected_attempt})"
                    )
                if expected_owner is not None and task.owner != expected_owner:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} owner changed ({task.owner!r} != {expected_owner!r})"
                    )
                if expected_attachment_id is not None:
                    active = self._conn.execute(
                        "SELECT id FROM task_attachments "
                        "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                        (task_id,),
                    ).fetchone()
                    if active is None or int(active["id"]) != expected_attachment_id:
                        raise LeaseOwnershipError(
                            f"Task {task_id!r} active attachment changed before lease renewal"
                        )
                expired = task.lease_until is not None and task.lease_until <= ts
                if task.owner != worker and not expired:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} is owned by {task.owner!r}, not {worker!r}"
                    )
                self._conn.execute(
                    "UPDATE tasks SET owner = ?, lease_until = ?, updated_at = ? WHERE id = ?",
                    (worker, lease_until, ts, task_id),
                )
                self._sync_legacy_task_fields_locked(task_id, lease_expires_at=lease_until)
                updated = self._select_task(task_id)
                self._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return updated
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def renew_lease(
        self,
        task_id: str,
        worker: str,
        *,
        lease_seconds: float = 900.0,
        now: float | None = None,
    ) -> TaskRecordV2:
        ts = time.time() if now is None else float(now)
        lease_until = ts + max(1.0, float(lease_seconds))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                task = self._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if task.status not in HELD_STATUSES:
                    raise TaskStoreError(
                        f"Cannot renew lease on task {task_id!r} in status {task.status.value!r}"
                    )
                if task.owner != worker:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} is owned by {task.owner!r}, not {worker!r}"
                    )
                self._conn.execute(
                    "UPDATE tasks SET lease_until = ?, updated_at = ? WHERE id = ?",
                    (lease_until, ts, task_id),
                )
                updated = self._select_task(task_id)
                self._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return updated
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def release_expired_leases(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
        machine: str | None = None,
        labels: Sequence[str] | None = None, reject_labels: Sequence[str] | None = None, allow_owner: str | None = None,
        exclude_attached: bool = False,
        only_v2_managed: bool = False,
        now: float | None = None,
    ) -> list[str]:
        """Return expired ``claimed``/``started`` tasks in scope to ``queued`` atomically."""
        ts = time.time() if now is None else float(now)
        label_sql, label_params = build_label_filter_sql(labels, reject_labels=reject_labels, allow_owner=allow_owner, table_alias="tasks")
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                att_filter = (
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM task_attachments a "
                    "  WHERE a.task_id = tasks.id AND a.detached_at IS NULL"
                    ") "
                    if exclude_attached
                    else ""
                )
                v2_filter = "AND core_v2_managed = 1 " if only_v2_managed else ""
                legacy_res_filter = no_active_legacy_reservation_sql(self._conn, "tasks")
                rows = self._conn.execute(
                    "SELECT id, status, owner, target_machine FROM tasks "
                    "WHERE status IN ('claimed', 'started') "
                    "AND lease_until IS NOT NULL AND lease_until <= ? "
                    "AND (? IS NULL OR repo = ?) "
                    "AND (? IS NULL OR target IS NULL OR target = ?) "
                    f"{v2_filter}"
                    f"{legacy_res_filter}"
                    f"{att_filter}"
                    f"{label_sql}",
                    (ts, repo, repo, target, target, *label_params),
                ).fetchall()
                released: list[str] = []
                for row in rows:
                    if not row_machine_matches(row["target_machine"], machine):
                        continue
                    tid = str(row["id"])
                    self._conn.execute(
                        "UPDATE tasks SET status = 'queued', owner = NULL, "
                        "lease_until = NULL, claimed_at = NULL, round_started_at = NULL, "
                        "pickup_confirmed_at = NULL, updated_at = ? WHERE id = ?",
                        (ts, tid),
                    )
                    self._sync_legacy_task_fields_locked(
                        tid, owner_session_id=None, lease_expires_at=None
                    )
                    self._audit(
                        tid,
                        ts=ts,
                        from_status=str(row["status"]),
                        to_status=TaskStatusV2.QUEUED.value,
                        worker=str(row["owner"]) if row["owner"] is not None else None,
                        note="lease_expired",
                    )
                    released.append(tid)
                self._conn.execute("COMMIT")
                return released
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def start_task(
        self,
        task_id: str,
        worker: str,
        *,
        now: float | None = None,
    ) -> TaskRecordV2:
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                task = self._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if task.owner != worker:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} is owned by {task.owner!r}, not {worker!r}"
                    )
                if task.status is TaskStatusV2.STARTED:
                    self._conn.execute("COMMIT")
                    return task
                if task.status is not TaskStatusV2.CLAIMED:
                    raise TaskStoreError(
                        f"Cannot start task {task_id!r} from status {task.status.value!r}"
                    )
                self._conn.execute(
                    "UPDATE tasks SET status = 'started', claimed_at = NULL, "
                    "round_started_at = ?, pickup_confirmed_at = NULL, updated_at = ? WHERE id = ?",
                    (ts, ts, task_id),
                )
                self._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=TaskStatusV2.STARTED.value,
                    worker=worker,
                    note="start",
                )
                updated = self._select_task(task_id)
                self._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return updated
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
