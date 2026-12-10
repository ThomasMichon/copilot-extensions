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
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .models import (
    ACTIVE_DEDUP_STATUSES,
    CONCLUDED_STATUSES,
    HELD_STATUSES,
    TERMINAL_STATUSES,
    AttachmentV2,
    CreateTaskOutcome,
    DedupConflictError,
    IdempotencyConflictError,
    InboxEntryV2,
    LeaseOwnershipError,
    TaskEventV2,
    TaskRecordV2,
    TaskStatusV2,
    TaskStoreError,
    parse_json_dict,
    parse_optional_json_dict,
    payload_hash,
)
from .schema import migrate_core_v2_schema
from .store_attachments import _StoreAttachmentsMixin

__all__ = [
    "ACTIVE_DEDUP_STATUSES",
    "CONCLUDED_STATUSES",
    "HELD_STATUSES",
    "TERMINAL_STATUSES",
    "AttachmentV2",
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
]


_TASK_SELECT_COLS = (
    "id, repo, dedup_key, status, prompt, payload, result, target, "
    "owner, lease_until, require_verification, attempt, created_at, updated_at, "
    "not_before, pending_dedup_key, pending_worktree_id, execution_key"
)


class TaskStoreV2(_StoreAttachmentsMixin):
    """Thread-safe SQLite store implementing ``agent-dispatch`` core_v2."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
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
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._lock:
            migrate_core_v2_schema(self._conn)
            att_cols = {
                str(r["name"]) for r in self._conn.execute("PRAGMA table_info(task_attachments)")
            }
            self._attachments_has_legacy_session_id = "session_id" in att_cols
        if sys.platform != "win32":
            for path_item in (
                self._db_path,
                Path(f"{self._db_path}-wal"),
                Path(f"{self._db_path}-shm"),
            ):
                if path_item.exists():
                    os.chmod(path_item, 0o600)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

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
            execution_key=(
                str(row["execution_key"]) if row["execution_key"] is not None else None
            ),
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

    def create_task(
        self,
        *,
        repo: str,
        prompt: str,
        dedup_key: str | None = None,
        request_id: str | None = None,
        payload: Mapping[str, Any] | None = None,
        target: str | None = None,
        require_verification: bool = False,
        status: TaskStatusV2 = TaskStatusV2.QUEUED,
        now: float | None = None,
    ) -> CreateTaskOutcome:
        """Create a task with distinct request-idempotency and active-work deduplication."""
        if not repo or not repo.strip():
            raise ValueError("repo must be a non-empty string")
        if status not in (TaskStatusV2.PROPOSED, TaskStatusV2.QUEUED):
            raise ValueError(f"initial task status must be proposed or queued, got {status.value!r}")
        ts = time.time() if now is None else float(now)
        payload_dict = dict(payload or {})
        req_hash = payload_hash({
            "repo": repo,
            "prompt": prompt,
            "dedup_key": dedup_key,
            "payload": payload_dict,
            "target": target,
            "require_verification": bool(require_verification),
            "status": status.value,
        })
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
                self._conn.execute(
                    "INSERT INTO tasks ("
                    "  id, repo, dedup_key, status, prompt, payload, result, target, "
                    "  owner, lease_until, require_verification, attempt, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, NULL, ?, NULL, NULL, ?, 0, ?, ?)",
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
        limit: int = 100,
    ) -> list[TaskRecordV2]:
        status_val = status.value if status is not None else None
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_TASK_SELECT_COLS} "  # noqa: S608
                "FROM tasks "
                "WHERE (? IS NULL OR repo = ?) "
                "AND (? IS NULL OR status = ?) "
                "AND (? IS NULL OR target = ?) "
                "ORDER BY created_at ASC, id ASC LIMIT ?",
                (repo, repo, status_val, status_val, target, target, max(1, int(limit))),
            ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def claim_next(
        self,
        worker: str,
        *,
        repo: str | None = None,
        target: str | None = None,
        lease_seconds: float = 900.0,
        pending_only: bool = False,
        now: float | None = None,
    ) -> TaskRecordV2 | None:
        """Atomically claim the oldest eligible queued task (honoring ``not_before``)."""
        ts = time.time() if now is None else float(now)
        lease_until = ts + max(1.0, float(lease_seconds))
        pending_clause = "AND pending_dedup_key IS NOT NULL " if pending_only else ""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT id, attempt, pending_dedup_key FROM tasks "
                    "WHERE status = 'queued' "
                    "AND (not_before IS NULL OR not_before <= ?) "
                    "AND (? IS NULL OR repo = ?) "
                    "AND (? IS NULL OR target IS NULL OR target = ?) "
                    f"{pending_clause}"
                    "ORDER BY created_at ASC, id ASC LIMIT 1",
                    (ts, repo, repo, target, target),
                ).fetchone()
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
                    "attempt = ?, pending_dedup_key = ?, execution_key = ?, "
                    "target = COALESCE(target, ?), not_before = 0.0, updated_at = ? WHERE id = ?",
                    (worker, lease_until, next_attempt, dedup_key, dedup_key, target, ts, task_id),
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
                updated = self._select_task(task_id)
                self._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return updated
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def record_pending_workspace(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        worktree_id: str,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Durably record an allocated workspace before invoking ``bridge.ensure_session()``."""
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                task = self._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if task.status not in HELD_STATUSES or task.owner != worker or task.attempt != expected_attempt:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} ownership changed before workspace persistence"
                    )
                self._conn.execute(
                    "UPDATE tasks SET pending_worktree_id = ?, updated_at = ? WHERE id = ?",
                    (worktree_id, ts, task_id),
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
        exclude_attached: bool = False,
        now: float | None = None,
    ) -> list[str]:
        """Return expired ``claimed``/``started`` tasks in scope to ``queued`` atomically."""
        ts = time.time() if now is None else float(now)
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
                rows = self._conn.execute(
                    "SELECT id, status, owner FROM tasks "
                    "WHERE status IN ('claimed', 'started') "
                    "AND lease_until IS NOT NULL AND lease_until <= ? "
                    "AND (? IS NULL OR repo = ?) "
                    "AND (? IS NULL OR target IS NULL OR target = ?) "
                    f"{att_filter}",
                    (ts, repo, repo, target, target),
                ).fetchall()
                released: list[str] = []
                for row in rows:
                    tid = str(row["id"])
                    self._conn.execute(
                        "UPDATE tasks SET status = 'queued', owner = NULL, "
                        "lease_until = NULL, updated_at = ? WHERE id = ?",
                        (ts, tid),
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
                    "UPDATE tasks SET status = 'started', updated_at = ? WHERE id = ?",
                    (ts, task_id),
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

    def yield_task(
        self,
        task_id: str,
        worker: str | None = None,
        *,
        note: str | None = None,
        retry_after: float | None = None,
        preserve_pending: bool = False,
        now: float | None = None,
    ) -> TaskRecordV2:
        ts = time.time() if now is None else float(now)
        not_before = (ts + max(0.0, float(retry_after))) if retry_after is not None else 0.0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                task = self._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if task.status not in HELD_STATUSES:
                    raise TaskStoreError(
                        f"Cannot yield task {task_id!r} from status {task.status.value!r}"
                    )
                if worker is not None and task.owner != worker:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} is owned by {task.owner!r}, not {worker!r}"
                    )
                if preserve_pending:
                    self._conn.execute(
                        "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                        "not_before = ?, updated_at = ? WHERE id = ?",
                        (not_before, ts, task_id),
                    )
                else:
                    # If an active attachment already exists for this yielded task, detach it
                    # and record durable session + workspace cleanup obligations atomically so
                    # the next dispatch attempt never leaks the prior worker or workspace.
                    active_att = self._conn.execute(
                        "SELECT id, bridge_session_id, worktree_id FROM task_attachments "
                        "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                        (task_id,),
                    ).fetchone()
                    if active_att is not None:
                        att_sid = str(active_att["bridge_session_id"] or "")
                        if att_sid:
                            self._conn.execute(
                                "INSERT OR IGNORE INTO v2_session_cleanups "
                                "(dedup_key, task_id, bridge_session_id, repo, target, created_at) "
                                "VALUES (?, ?, ?, ?, ?, ?)",
                                (
                                    f"yield-stop:{task_id}:{att_sid}",
                                    task_id,
                                    att_sid,
                                    task.repo,
                                    task.target,
                                    ts,
                                ),
                            )
                        if active_att["worktree_id"] is not None:
                            self._conn.execute(
                                "INSERT OR IGNORE INTO v2_workspace_cleanups "
                                "(worktree_id, task_id, repo, target, created_at) "
                                "VALUES (?, ?, ?, ?, ?)",
                                (
                                    str(active_att["worktree_id"]),
                                    task_id,
                                    task.repo,
                                    task.target,
                                    ts,
                                ),
                            )
                        self._conn.execute(
                            "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                            "WHERE id = ? AND detached_at IS NULL",
                            (ts, "yielded", int(active_att["id"])),
                        )
                    else:
                        # Pre-binding yield: preserve cleanup obligations for any pending
                        # workspace or potentially-created remote session before clearing them.
                        if task.pending_worktree_id:
                            self._conn.execute(
                                "INSERT OR IGNORE INTO v2_workspace_cleanups "
                                "(worktree_id, task_id, repo, target, created_at) "
                                "VALUES (?, ?, ?, ?, ?)",
                                (task.pending_worktree_id, task_id, task.repo, task.target, ts),
                            )
                        if task.pending_dedup_key:
                            self._conn.execute(
                                "INSERT OR IGNORE INTO v2_session_cleanups "
                                "(dedup_key, task_id, bridge_session_id, repo, target, created_at) "
                                "VALUES (?, ?, NULL, ?, ?, ?)",
                                (task.pending_dedup_key, task_id, task.repo, task.target, ts),
                            )
                    self._conn.execute(
                        "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                        "not_before = ?, pending_dedup_key = NULL, pending_worktree_id = NULL, "
                        "execution_key = NULL, updated_at = ? WHERE id = ?",
                        (not_before, ts, task_id),
                    )
                self._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=TaskStatusV2.QUEUED.value,
                    worker=worker or task.owner,
                    note=note or "yield",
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

    def submit_task(
        self,
        task_id: str,
        worker: str,
        *,
        result: Mapping[str, Any] | None = None,
        note: str | None = None,
        request_id: str | None = None,
        expected_execution_key: str | None = None,
        expected_attempt: int | None = None,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Transition a held task to ``submitted`` (releasing active dedup if unverified)."""
        return self._conclude_task(
            task_id,
            target_status=TaskStatusV2.SUBMITTED,
            worker=worker,
            result=result,
            note=note or "submit",
            request_id=request_id,
            expected_execution_key=expected_execution_key,
            expected_attempt=expected_attempt,
            now=now,
        )

    def complete_task(
        self,
        task_id: str,
        *,
        worker: str | None = None,
        result: Mapping[str, Any] | None = None,
        note: str | None = None,
        request_id: str | None = None,
        expected_execution_key: str | None = None,
        expected_attempt: int | None = None,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Transition a held or submitted task to terminal ``completed`` (releasing dedup)."""
        return self._conclude_task(
            task_id,
            target_status=TaskStatusV2.COMPLETED,
            worker=worker,
            result=result,
            note=note or "complete",
            request_id=request_id,
            expected_execution_key=expected_execution_key,
            expected_attempt=expected_attempt,
            now=now,
        )

    def abandon_task(
        self,
        task_id: str,
        *,
        note: str | None = None,
        request_id: str | None = None,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Transition a non-terminal task to terminal ``abandoned`` (releasing dedup)."""
        return self._conclude_task(
            task_id,
            target_status=TaskStatusV2.ABANDONED,
            worker=None,
            result=None,
            note=note or "abandon",
            request_id=request_id,
            expected_execution_key=None,
            expected_attempt=None,
            now=now,
        )

    def _conclude_task(
        self,
        task_id: str,
        *,
        target_status: TaskStatusV2,
        worker: str | None,
        result: Mapping[str, Any] | None,
        note: str,
        request_id: str | None,
        expected_execution_key: str | None,
        expected_attempt: int | None,
        now: float | None,
    ) -> TaskRecordV2:
        ts = time.time() if now is None else float(now)
        scope = f"transition:{target_status.value}:{task_id}"
        result_dict = dict(result) if result is not None else None
        req_hash = payload_hash({
            "task_id": task_id,
            "target_status": target_status.value,
            "worker": worker,
            "result": result_dict,
        })
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if request_id is not None:
                    idem = self._conn.execute(
                        "SELECT payload_hash, task_id FROM v2_request_idempotency "
                        "WHERE scope = ? AND request_id = ?",
                        (scope, request_id),
                    ).fetchone()
                    if idem is not None:
                        if str(idem["payload_hash"]) != req_hash:
                            raise IdempotencyConflictError(
                                f"request_id {request_id!r} already used with a different payload"
                            )
                        existing = self._select_task(str(idem["task_id"]))
                        self._conn.execute("COMMIT")
                        if existing is None:
                            raise KeyError(f"Task {task_id!r} not found")
                        return existing

                task = self._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if target_status is TaskStatusV2.SUBMITTED:
                    if task.status not in HELD_STATUSES:
                        raise TaskStoreError(
                            f"Cannot submit task {task_id!r} from status {task.status.value!r}"
                        )
                    if worker is not None and task.owner != worker:
                        raise LeaseOwnershipError(
                            f"Task {task_id!r} is owned by {task.owner!r}, not {worker!r}"
                        )
                    if (
                        expected_execution_key is not None
                        and task.execution_key != expected_execution_key
                    ):
                        raise LeaseOwnershipError(
                            f"Stale execution key {expected_execution_key!r} for task {task_id!r} "
                            f"(current {task.execution_key!r})"
                        )
                    if expected_attempt is not None and task.attempt != expected_attempt:
                        raise LeaseOwnershipError(
                            f"Stale attempt {expected_attempt} for task {task_id!r} "
                            f"(current {task.attempt})"
                        )
                elif target_status is TaskStatusV2.COMPLETED:
                    if task.status not in (
                        TaskStatusV2.CLAIMED,
                        TaskStatusV2.STARTED,
                        TaskStatusV2.SUBMITTED,
                    ):
                        raise TaskStoreError(
                            f"Cannot complete task {task_id!r} from status {task.status.value!r}"
                        )
                    if worker is not None and task.status in HELD_STATUSES and task.owner != worker:
                        raise LeaseOwnershipError(
                            f"Task {task_id!r} is owned by {task.owner!r}, not {worker!r}"
                        )
                    if (
                        expected_execution_key is not None
                        and task.execution_key != expected_execution_key
                    ):
                        raise LeaseOwnershipError(
                            f"Stale execution key {expected_execution_key!r} for task {task_id!r} "
                            f"(current {task.execution_key!r})"
                        )
                    if expected_attempt is not None and task.attempt != expected_attempt:
                        raise LeaseOwnershipError(
                            f"Stale attempt {expected_attempt} for task {task_id!r} "
                            f"(current {task.attempt})"
                        )
                elif target_status is TaskStatusV2.ABANDONED:
                    if task.status in TERMINAL_STATUSES:
                        raise TaskStoreError(
                            f"Cannot abandon task {task_id!r} in terminal status {task.status.value!r}"
                        )

                result_json = (
                    json.dumps(result_dict, sort_keys=True, separators=(",", ":"))
                    if result_dict is not None
                    else (
                        json.dumps(task.result, sort_keys=True, separators=(",", ":"))
                        if task.result is not None
                        else None
                    )
                )
                awaiting_verification = (
                    target_status is TaskStatusV2.SUBMITTED and task.require_verification
                )
                if task.pending_worktree_id and not awaiting_verification:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO v2_workspace_cleanups "
                        "(worktree_id, task_id, repo, target, created_at) VALUES (?, ?, ?, ?, ?)",
                        (task.pending_worktree_id, task_id, task.repo, task.target, ts),
                    )
                if task.pending_dedup_key:
                    has_active_att = self._conn.execute(
                        "SELECT 1 FROM task_attachments "
                        "WHERE task_id = ? AND detached_at IS NULL LIMIT 1",
                        (task_id,),
                    ).fetchone()
                    if has_active_att is None:
                        self._conn.execute(
                            "INSERT OR IGNORE INTO v2_session_cleanups "
                            "(dedup_key, task_id, bridge_session_id, repo, target, created_at) "
                            "VALUES (?, ?, NULL, ?, ?, ?)",
                            (task.pending_dedup_key, task_id, task.repo, task.target, ts),
                        )
                        if not task.pending_worktree_id and not awaiting_verification:
                            self._conn.execute(
                                "INSERT OR IGNORE INTO v2_workspace_key_cleanups "
                                "(dedup_key, task_id, repo, target, created_at) "
                                "VALUES (?, ?, ?, ?, ?)",
                                (task.pending_dedup_key, task_id, task.repo, task.target, ts),
                            )
                next_pending_wt = task.pending_worktree_id if awaiting_verification else None
                self._conn.execute(
                    "UPDATE tasks SET status = ?, result = ?, lease_until = NULL, "
                    "not_before = 0.0, pending_dedup_key = NULL, pending_worktree_id = ?, "
                    "updated_at = ? WHERE id = ?",
                    (target_status.value, result_json, next_pending_wt, ts, task_id),
                )
                self._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=target_status.value,
                    worker=worker or task.owner,
                    note=note,
                )
                if request_id is not None:
                    self._conn.execute(
                        "INSERT INTO v2_request_idempotency "
                        "(scope, request_id, payload_hash, task_id, response_json, created_at) "
                        "VALUES (?, ?, ?, ?, '{}', ?)",
                        (scope, request_id, req_hash, task_id, ts),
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
