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


class TaskStoreV2:
    """Thread-safe SQLite store implementing ``agent-dispatch`` core_v2."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32" and not self._db_path.exists():
            fd = os.open(self._db_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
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
        if sys.platform != "win32" and self._db_path.exists():
            os.chmod(self._db_path, 0o600)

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
        )

    def _select_task(self, task_id: str) -> TaskRecordV2 | None:
        row = self._conn.execute(
            "SELECT id, repo, dedup_key, status, prompt, payload, result, target, "
            "owner, lease_until, require_verification, attempt, created_at, updated_at "
            "FROM tasks WHERE id = ?",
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
            "SELECT id, repo, dedup_key, status, prompt, payload, result, target, "
            "owner, lease_until, require_verification, attempt, created_at, updated_at "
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
                "SELECT id, repo, dedup_key, status, prompt, payload, result, target, "
                "owner, lease_until, require_verification, attempt, created_at, updated_at "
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
        now: float | None = None,
    ) -> TaskRecordV2 | None:
        """Atomically claim the oldest queued eligible task for ``worker``."""
        ts = time.time() if now is None else float(now)
        lease_until = ts + max(1.0, float(lease_seconds))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT id, attempt FROM tasks "
                    "WHERE status = 'queued' "
                    "AND (? IS NULL OR repo = ?) "
                    "AND (? IS NULL OR target IS NULL OR target = ?) "
                    "ORDER BY created_at ASC, id ASC LIMIT 1",
                    (repo, repo, target, target),
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return None
                task_id = str(row["id"])
                next_attempt = int(row["attempt"] or 0) + 1
                self._conn.execute(
                    "UPDATE tasks SET status = 'claimed', owner = ?, lease_until = ?, "
                    "attempt = ?, updated_at = ? WHERE id = ?",
                    (worker, lease_until, next_attempt, ts, task_id),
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

    def release_expired_leases(self, *, now: float | None = None) -> list[str]:
        """Return expired ``claimed``/``started`` tasks to ``queued`` atomically."""
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT id, status, owner FROM tasks "
                    "WHERE status IN ('claimed', 'started') "
                    "AND lease_until IS NOT NULL AND lease_until <= ?",
                    (ts,),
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
        now: float | None = None,
    ) -> TaskRecordV2:
        ts = time.time() if now is None else float(now)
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
                self._conn.execute(
                    "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (ts, task_id),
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
                self._conn.execute(
                    "UPDATE tasks SET status = ?, result = ?, lease_until = NULL, updated_at = ? "
                    "WHERE id = ?",
                    (target_status.value, result_json, ts, task_id),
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

    def post_inbox(
        self,
        task_id: str,
        *,
        body: str,
        kind: str = "steer",
        sender: str | None = None,
        now: float | None = None,
    ) -> InboxEntryV2:
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if self._select_task(task_id) is None:
                    raise KeyError(f"Task {task_id!r} not found")
                cur = self._conn.execute(
                    "INSERT INTO task_inbox (task_id, kind, sender, body, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (task_id, kind, sender, body, ts),
                )
                entry_id = int(cur.lastrowid or 0)
                self._conn.execute("COMMIT")
                return InboxEntryV2(
                    id=entry_id,
                    task_id=task_id,
                    kind=kind,
                    sender=sender,
                    body=body,
                    created_at=ts,
                    consumed_at=None,
                    consumed_by=None,
                )
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def take_inbox(
        self,
        task_id: str,
        worker: str,
        *,
        now: float | None = None,
    ) -> list[InboxEntryV2]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    "SELECT id, task_id, kind, sender, body, created_at "
                    "FROM task_inbox WHERE task_id = ? AND consumed_at IS NULL "
                    "ORDER BY id ASC",
                    (task_id,),
                ).fetchall()
                entries: list[InboxEntryV2] = []
                for r in rows:
                    self._conn.execute(
                        "UPDATE task_inbox SET consumed_at = ?, consumed_by = ? WHERE id = ?",
                        (ts, worker, int(r["id"])),
                    )
                    entries.append(
                        InboxEntryV2(
                            id=int(r["id"]),
                            task_id=str(r["task_id"]),
                            kind=str(r["kind"]),
                            sender=str(r["sender"]) if r["sender"] is not None else None,
                            body=str(r["body"]),
                            created_at=float(r["created_at"]),
                            consumed_at=ts,
                            consumed_by=worker,
                        )
                    )
                self._conn.execute("COMMIT")
                return entries
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def attach_session(
        self,
        task_id: str,
        *,
        bridge_session_id: str,
        worktree_id: str | None = None,
        detach_reason: str = "replaced",
        now: float | None = None,
    ) -> AttachmentV2:
        """Idempotently attach ``(bridge_session_id, worktree_id)`` to ``task_id``."""
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if self._select_task(task_id) is None:
                    raise KeyError(f"Task {task_id!r} not found")
                active = self._conn.execute(
                    "SELECT id, task_id, bridge_session_id, worktree_id, attached_at, "
                    "detached_at, detach_reason FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if (
                    active is not None
                    and str(active["bridge_session_id"] or "") == bridge_session_id
                    and (
                        (str(active["worktree_id"]) if active["worktree_id"] is not None else None)
                        == worktree_id
                    )
                ):
                    self._conn.execute("COMMIT")
                    return self._row_to_attachment(active)
                if active is not None:
                    self._conn.execute(
                        "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                        "WHERE task_id = ? AND detached_at IS NULL",
                        (ts, detach_reason, task_id),
                    )
                cur = self._conn.execute(
                    "INSERT INTO task_attachments "
                    "(task_id, bridge_session_id, worktree_id, attached_at, detached_at, detach_reason) "
                    "VALUES (?, ?, ?, ?, NULL, NULL)",
                    (task_id, bridge_session_id, worktree_id, ts),
                )
                att_id = int(cur.lastrowid or 0)
                self._conn.execute("COMMIT")
                return AttachmentV2(
                    id=att_id,
                    task_id=task_id,
                    bridge_session_id=bridge_session_id,
                    worktree_id=worktree_id,
                    attached_at=ts,
                    detached_at=None,
                    detach_reason=None,
                )
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def detach_active_attachment(
        self,
        task_id: str,
        *,
        reason: str = "concluded",
        now: float | None = None,
    ) -> bool:
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._conn.execute(
                "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                "WHERE task_id = ? AND detached_at IS NULL",
                (ts, reason, task_id),
            )
            return cur.rowcount > 0

    def _row_to_attachment(self, row: sqlite3.Row) -> AttachmentV2:
        return AttachmentV2(
            id=int(row["id"]),
            task_id=str(row["task_id"]),
            bridge_session_id=str(row["bridge_session_id"] or ""),
            worktree_id=str(row["worktree_id"]) if row["worktree_id"] is not None else None,
            attached_at=float(row["attached_at"]),
            detached_at=float(row["detached_at"]) if row["detached_at"] is not None else None,
            detach_reason=str(row["detach_reason"]) if row["detach_reason"] is not None else None,
        )

    def active_attachment(self, task_id: str) -> AttachmentV2 | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, task_id, bridge_session_id, worktree_id, attached_at, "
                "detached_at, detach_reason FROM task_attachments "
                "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            return self._row_to_attachment(row) if row is not None else None

    def list_active_attachments(self) -> list[AttachmentV2]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, task_id, bridge_session_id, worktree_id, attached_at, "
                "detached_at, detach_reason FROM task_attachments "
                "WHERE detached_at IS NULL ORDER BY attached_at ASC, id ASC"
            ).fetchall()
            return [self._row_to_attachment(r) for r in rows]

    def list_attachments(self, task_id: str) -> list[AttachmentV2]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, task_id, bridge_session_id, worktree_id, attached_at, "
                "detached_at, detach_reason FROM task_attachments "
                "WHERE task_id = ? ORDER BY attached_at DESC, id DESC",
                (task_id,),
            ).fetchall()
            return [self._row_to_attachment(r) for r in rows]

    def list_events(self, task_id: str) -> list[TaskEventV2]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, task_id, ts, from_status, to_status, worker, note "
                "FROM task_events WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
            return [
                TaskEventV2(
                    id=int(r["id"]),
                    task_id=str(r["task_id"]),
                    ts=float(r["ts"]),
                    from_status=str(r["from_status"]) if r["from_status"] is not None else None,
                    to_status=str(r["to_status"]),
                    worker=str(r["worker"]) if r["worker"] is not None else None,
                    note=str(r["note"]) if r["note"] is not None else None,
                )
                for r in rows
            ]
