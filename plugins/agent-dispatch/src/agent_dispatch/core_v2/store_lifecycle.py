"""Task yield, suspension, and conclusion transitions for ``TaskStoreV2``."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from .admission import no_active_legacy_reservation_sql, row_machine_matches
from .models import (
    HELD_STATUSES,
    TERMINAL_STATUSES,
    IdempotencyConflictError,
    LeaseOwnershipError,
    TaskRecordV2,
    TaskStatusV2,
    TaskStoreError,
    build_label_filter_sql,
    payload_hash,
)

if TYPE_CHECKING:
    from .store import TaskStoreV2


class _StoreLifecycleMixin:
    """Task yield, suspend, submit, complete, and abandon transitions."""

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
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        not_before = (ts + max(0.0, float(retry_after))) if retry_after is not None else 0.0
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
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
                    store._conn.execute(
                        "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                        "claimed_at = NULL, round_started_at = NULL, not_before = ?, "
                        "updated_at = ? WHERE id = ?",
                        (not_before, ts, task_id),
                    )
                else:
                    active_att = store._conn.execute(
                        "SELECT id, bridge_session_id, worktree_id FROM task_attachments "
                        "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                        (task_id,),
                    ).fetchone()
                    if active_att is not None:
                        att_sid = str(active_att["bridge_session_id"] or "")
                        if att_sid:
                            store._conn.execute(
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
                            store._conn.execute(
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
                        store._conn.execute(
                            "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                            "WHERE id = ? AND detached_at IS NULL",
                            (ts, "yielded", int(active_att["id"])),
                        )
                    else:
                        if task.pending_worktree_id:
                            store._conn.execute(
                                "INSERT OR IGNORE INTO v2_workspace_cleanups "
                                "(worktree_id, task_id, repo, target, created_at) "
                                "VALUES (?, ?, ?, ?, ?)",
                                (task.pending_worktree_id, task_id, task.repo, task.target, ts),
                            )
                        if task.pending_dedup_key:
                            req_json = json.dumps(
                                {
                                    "task_id": task_id,
                                    "repo": task.repo,
                                    "target": task.target,
                                    "worktree_id": task.pending_worktree_id,
                                    "prompt": task.prompt,
                                    "payload": task.payload,
                                },
                                sort_keys=True,
                                separators=(",", ":"),
                            )
                            store._conn.execute(
                                "INSERT OR IGNORE INTO v2_session_cleanups "
                                "(dedup_key, task_id, bridge_session_id, repo, target, "
                                " created_at, blocks_claim, request_json) "
                                "VALUES (?, ?, NULL, ?, ?, ?, ?, ?)",
                                (
                                    task.pending_dedup_key,
                                    task_id,
                                    task.repo,
                                    task.target,
                                    ts,
                                    1 if task.pending_launch_attempted else 0,
                                    req_json,
                                ),
                            )
                            if not task.pending_worktree_id:
                                store._conn.execute(
                                    "INSERT OR IGNORE INTO v2_workspace_key_cleanups "
                                    "(dedup_key, task_id, repo, target, created_at) "
                                    "VALUES (?, ?, ?, ?, ?)",
                                    (task.pending_dedup_key, task_id, task.repo, task.target, ts),
                                )
                    store._conn.execute(
                        "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                        "claimed_at = NULL, round_started_at = NULL, resume_started_at = NULL, "
                        "parked_at = NULL, pickup_confirmed_at = NULL, not_before = ?, "
                        "prompt = COALESCE(recovery_prompt, prompt), recovery_prompt = NULL, "
                        "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                        "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                        "pending_launch_copilot_args = NULL, pending_launch_worktree_dir = NULL, "
                        "pending_delivery_key = NULL, "
                        "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                        "pending_closeout_delivery_key = NULL, pending_closeout_delivery_prompt = NULL, "
                        "pending_closeout_delivery_inbox_ids = NULL, "
                        "execution_key = NULL, updated_at = ? WHERE id = ?",
                        (not_before, ts, task_id),
                    )
                    store._sync_legacy_task_fields_locked(
                        task_id, owner_session_id=None, lease_expires_at=None
                    )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=TaskStatusV2.QUEUED.value,
                    worker=worker or task.owner,
                    note=note or "yield",
                )
                updated = store._select_task(task_id)
                store._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return updated
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def suspend_task(
        self,
        task_id: str,
        worker: str | None = None,
        *,
        reason: str | None = None,
        expected_attempt: int | None = None,
        expected_execution_key: str | None = None,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Suspend a held task, freeing its running slot while retaining its active attachment."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if task.status is TaskStatusV2.SUSPENDED:
                    if expected_attempt is not None and task.attempt != expected_attempt:
                        raise LeaseOwnershipError(
                            f"Stale attempt {expected_attempt} for task {task_id!r} "
                            f"(current {task.attempt})"
                        )
                    store._conn.execute("COMMIT")
                    return task
                if task.status not in HELD_STATUSES:
                    raise TaskStoreError(
                        f"Cannot suspend task {task_id!r} from status {task.status.value!r}"
                    )
                if worker is not None and task.owner != worker:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} is owned by {task.owner!r}, not {worker!r}"
                    )
                if expected_attempt is not None and task.attempt != expected_attempt:
                    raise LeaseOwnershipError(
                        f"Stale attempt {expected_attempt} for task {task_id!r} "
                        f"(current {task.attempt})"
                    )
                if (
                    expected_execution_key is not None
                    and task.execution_key != expected_execution_key
                ):
                    raise LeaseOwnershipError(
                        f"Stale execution key {expected_execution_key!r} for task {task_id!r} "
                        f"(current {task.execution_key!r})"
                    )
                has_active_att = store._conn.execute(
                    "SELECT 1 FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL LIMIT 1",
                    (task_id,),
                ).fetchone()
                if (
                    has_active_att is None
                    or task.pending_launch_attempted
                    or task.pending_worktree_id is not None
                ):
                    raise TaskStoreError(
                        f"Cannot suspend task {task_id!r} without a bound active attachment "
                        "or while launch resources are pending"
                    )
                has_pending_inbox = store._conn.execute(
                    "SELECT 1 FROM task_inbox "
                    "WHERE task_id = ? AND consumed_at IS NULL LIMIT 1",
                    (task_id,),
                ).fetchone()
                if has_pending_inbox is not None or task.pending_delivery_key is not None:
                    raise TaskStoreError(
                        f"Cannot suspend task {task_id!r} while unconsumed inbox messages are pending"
                    )
                store._conn.execute(
                    "UPDATE tasks SET status = 'suspended', owner = NULL, lease_until = NULL, "
                    "claimed_at = NULL, round_started_at = NULL, resume_started_at = NULL, "
                    "suspended_at = ?, parked_at = NULL, pickup_confirmed_at = NULL, "
                    "suspend_reason = ?, not_before = 0.0, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                    "pending_launch_copilot_args = NULL, pending_launch_worktree_dir = NULL, "
                    "pending_delivery_key = NULL, "
                    "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (ts, reason, ts, task_id),
                )
                store._sync_legacy_task_fields_locked(task_id, lease_expires_at=None)
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=TaskStatusV2.SUSPENDED.value,
                    worker=worker or task.owner,
                    note=reason or "suspend",
                )
                updated = store._select_task(task_id)
                store._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return updated
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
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
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        scope = f"transition:{target_status.value}:{task_id}"
        result_dict = dict(result) if result is not None else None
        req_hash = payload_hash({
            "task_id": task_id,
            "target_status": target_status.value,
            "worker": worker,
            "result": result_dict,
        })
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                if request_id is not None:
                    idem = store._conn.execute(
                        "SELECT payload_hash, task_id FROM v2_request_idempotency "
                        "WHERE scope = ? AND request_id = ?",
                        (scope, request_id),
                    ).fetchone()
                    if idem is not None:
                        if str(idem["payload_hash"]) != req_hash:
                            raise IdempotencyConflictError(
                                f"request_id {request_id!r} already used with a different payload"
                            )
                        existing = store._select_task(str(idem["task_id"]))
                        store._conn.execute("COMMIT")
                        if existing is None:
                            raise KeyError(f"Task {task_id!r} not found")
                        return existing

                task = store._select_task(task_id)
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
                    store._conn.execute(
                        "INSERT OR IGNORE INTO v2_workspace_cleanups "
                        "(worktree_id, task_id, repo, target, created_at) VALUES (?, ?, ?, ?, ?)",
                        (task.pending_worktree_id, task_id, task.repo, task.target, ts),
                    )
                active_att = store._conn.execute(
                    "SELECT id, bridge_session_id FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if active_att is not None:
                    if not awaiting_verification:
                        att_sid = str(active_att["bridge_session_id"] or "")
                        if att_sid:
                            store._conn.execute(
                                "INSERT OR IGNORE INTO v2_session_cleanups "
                                "(dedup_key, task_id, bridge_session_id, repo, target, created_at, blocks_claim) "
                                "VALUES (?, ?, ?, ?, ?, ?, 1)",
                                (
                                    f"conclude-stop:{task_id}:{att_sid}",
                                    task_id,
                                    att_sid,
                                    task.repo,
                                    task.target,
                                    ts,
                                ),
                            )
                elif task.pending_dedup_key and not awaiting_verification:
                    if task.pending_launch_attempted:
                        req_json = json.dumps(
                            {
                                "task_id": task_id,
                                "repo": task.repo,
                                "target": task.target,
                                "worktree_id": task.pending_worktree_id,
                                "prompt": task.prompt,
                                "payload": task.payload,
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                        store._conn.execute(
                            "INSERT OR IGNORE INTO v2_session_cleanups "
                            "(dedup_key, task_id, bridge_session_id, repo, target, created_at, "
                            " blocks_claim, request_json) VALUES (?, ?, NULL, ?, ?, ?, 1, ?)",
                            (task.pending_dedup_key, task_id, task.repo, task.target, ts, req_json),
                        )
                    if not task.pending_worktree_id:
                        store._conn.execute(
                            "INSERT OR IGNORE INTO v2_workspace_key_cleanups "
                            "(dedup_key, task_id, repo, target, created_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (task.pending_dedup_key, task_id, task.repo, task.target, ts),
                        )
                next_pending_wt = task.pending_worktree_id if awaiting_verification else None
                next_pending_dk = task.pending_dedup_key if awaiting_verification else None
                next_pending_la = (
                    int(task.pending_launch_attempted) if awaiting_verification else 0
                )
                next_pending_lp = task.pending_launch_prompt if awaiting_verification else None
                next_pending_ca = (
                    json.dumps(list(task.pending_launch_copilot_args), separators=(",", ":"))
                    if awaiting_verification and task.pending_launch_copilot_args is not None
                    else None
                )
                next_pending_wd = task.pending_launch_worktree_dir if awaiting_verification else None
                store._conn.execute(
                    "UPDATE tasks SET status = ?, owner = NULL, result = ?, lease_until = NULL, "
                    "claimed_at = NULL, round_started_at = NULL, resume_started_at = NULL, "
                    "suspended_at = NULL, parked_at = NULL, pickup_confirmed_at = NULL, "
                    "suspend_reason = NULL, "
                    "recovery_prompt = NULL, not_before = 0.0, pending_dedup_key = ?, "
                    "pending_worktree_id = ?, pending_launch_attempted = ?, "
                    "pending_launch_prompt = ?, pending_launch_copilot_args = ?, "
                    "pending_launch_worktree_dir = ?, "
                    "pending_delivery_key = NULL, pending_delivery_prompt = NULL, "
                    "pending_delivery_inbox_ids = NULL, updated_at = ? WHERE id = ?",
                    (
                        target_status.value,
                        result_json,
                        next_pending_dk,
                        next_pending_wt,
                        next_pending_la,
                        next_pending_lp,
                        next_pending_ca,
                        next_pending_wd,
                        ts,
                        task_id,
                    ),
                )
                if awaiting_verification:
                    store._sync_legacy_task_fields_locked(
                        task_id,
                        lease_expires_at=None,
                        completed_by=worker or task.owner,
                    )
                else:
                    store._sync_legacy_task_fields_locked(
                        task_id,
                        lease_expires_at=None,
                        owner_session_id=None,
                        completed_by=(
                            worker or task.owner
                            if target_status in (TaskStatusV2.SUBMITTED, TaskStatusV2.COMPLETED)
                            else None
                        ),
                    )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=target_status.value,
                    worker=worker or task.owner,
                    note=note,
                )
                if request_id is not None:
                    store._conn.execute(
                        "INSERT INTO v2_request_idempotency "
                        "(scope, request_id, payload_hash, task_id, response_json, created_at) "
                        "VALUES (?, ?, ?, ?, '{}', ?)",
                        (scope, request_id, req_hash, task_id, ts),
                    )
                updated = store._select_task(task_id)
                store._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return updated
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def list_pending_unattached_launches(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
        machine: str | None = None,
        labels: Sequence[str] | None = None,
        reject_labels: Sequence[str] | None = None,
        allow_owner: str | None = None,
        supervisor_id: str | None = None,
        now: float | None = None,
    ) -> list[TaskRecordV2]:
        """List queued or eligible CLAIMED unattached tasks retaining an in-flight keyed launch."""
        store = cast("TaskStoreV2", self)
        from .store import _TASK_SELECT_COLS

        ts = time.time() if now is None else float(now)
        label_sql, label_params = build_label_filter_sql(
            labels, reject_labels=reject_labels, allow_owner=allow_owner, table_alias="tasks"
        )
        with store._lock:
            legacy_res_sql = no_active_legacy_reservation_sql(store._conn, "tasks")
            rows = store._conn.execute(
                f"SELECT {_TASK_SELECT_COLS} FROM tasks "  # noqa: S608
                "WHERE core_v2_managed = 1 "
                f"{legacy_res_sql}"
                "AND pending_dedup_key IS NOT NULL "
                "AND pending_launch_attempted = 1 "
                "AND ("
                "  status = 'queued' "
                "  OR (status = 'claimed' AND ("
                "    (? IS NOT NULL AND owner = ?) "
                "    OR (lease_until IS NOT NULL AND lease_until <= ?)"
                "  ))"
                ") "
                "AND (? IS NULL OR repo = ?) "
                "AND (? IS NULL OR target IS NULL OR target = ?) "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM task_attachments a "
                "  WHERE a.task_id = tasks.id AND a.detached_at IS NULL"
                ") "
                f"{label_sql} "
                "ORDER BY created_at ASC, id ASC",
                (supervisor_id, supervisor_id, ts, repo, repo, target, target, *label_params),
            ).fetchall()
            return [
                task
                for r in rows
                if row_machine_matches((task := store._row_to_task(r)).target_machine, machine)
            ]

    def reclaim_timed_out_unattached_launch(
        self,
        task_id: str,
        *,
        supervisor_id: str,
        expected_attempt: int,
        reason: str = "pickup_timeout",
        max_attempts: int | None = None,
        retry_after: float = 30.0,
        enqueue_session_cleanup: bool = True,
        enqueue_workspace_key_cleanup: bool = True,
        now: float | None = None,
    ) -> bool:
        """Atomically tear down a timed-out or attempt-exhausted unattached launch."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None or task.attempt != expected_attempt:
                    store._conn.execute("COMMIT")
                    return False
                if task.status not in (TaskStatusV2.QUEUED, TaskStatusV2.CLAIMED):
                    store._conn.execute("COMMIT")
                    return False
                if task.status is TaskStatusV2.CLAIMED:
                    expired = task.lease_until is not None and task.lease_until <= ts
                    if task.owner != supervisor_id and not expired:
                        store._conn.execute("COMMIT")
                        return False
                has_att = store._conn.execute(
                    "SELECT 1 FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL LIMIT 1",
                    (task_id,),
                ).fetchone()
                if has_att is not None:
                    store._conn.execute("COMMIT")
                    return False
                if task.pending_worktree_id:
                    store._conn.execute(
                        "INSERT OR IGNORE INTO v2_workspace_cleanups "
                        "(worktree_id, task_id, repo, target, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (task.pending_worktree_id, task_id, task.repo, task.target, ts),
                    )
                if task.pending_dedup_key:
                    if task.pending_launch_attempted and enqueue_session_cleanup:
                        req_json = json.dumps(
                            {
                                "task_id": task_id,
                                "repo": task.repo,
                                "target": task.target,
                                "worktree_id": task.pending_worktree_id,
                                "prompt": task.prompt,
                                "payload": task.payload,
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                        store._conn.execute(
                            "INSERT OR IGNORE INTO v2_session_cleanups "
                            "(dedup_key, task_id, bridge_session_id, repo, target, created_at, "
                            " blocks_claim, request_json) VALUES (?, ?, NULL, ?, ?, ?, 1, ?)",
                            (task.pending_dedup_key, task_id, task.repo, task.target, ts, req_json),
                        )
                    if not task.pending_worktree_id and enqueue_workspace_key_cleanup:
                        store._conn.execute(
                            "INSERT OR IGNORE INTO v2_workspace_key_cleanups "
                            "(dedup_key, task_id, repo, target, created_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (task.pending_dedup_key, task_id, task.repo, task.target, ts),
                        )
                next_failures = (
                    task.failure_count
                    if reason == "launch_max_attempts"
                    and max_attempts is not None
                    and task.failure_count >= max_attempts
                    else (task.failure_count + 1)
                )
                exhausted = max_attempts is not None and next_failures >= max_attempts
                next_status = TaskStatusV2.DEAD_LETTER if exhausted else TaskStatusV2.QUEUED
                not_before = 0.0 if exhausted else (ts + max(0.0, float(retry_after)))
                store._conn.execute(
                    "UPDATE tasks SET status = ?, owner = NULL, lease_until = NULL, "
                    "claimed_at = NULL, round_started_at = NULL, resume_started_at = NULL, "
                    "parked_at = NULL, not_before = ?, failure_count = ?, "
                    "prompt = COALESCE(recovery_prompt, prompt), recovery_prompt = NULL, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                    "pending_launch_copilot_args = NULL, pending_launch_worktree_dir = NULL, "
                    "pending_delivery_key = NULL, "
                    "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                    "pending_closeout_delivery_key = NULL, pending_closeout_delivery_prompt = NULL, "
                    "pending_closeout_delivery_inbox_ids = NULL, "
                    "execution_key = NULL, updated_at = ? WHERE id = ?",
                    (next_status.value, not_before, next_failures, ts, task_id),
                )
                store._sync_legacy_task_fields_locked(
                    task_id, owner_session_id=None, lease_expires_at=None
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=next_status.value,
                    worker=task.owner or supervisor_id,
                    note=f"{reason}:max_attempts" if exhausted else reason,
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def mark_pickup_confirmed(
        self,
        task_id: str,
        *,
        expected_attempt: int,
        now: float | None = None,
    ) -> bool:
        """Record that a started session left ``starting``/``created`` and picked up the round."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            cur = store._conn.execute(
                "UPDATE tasks SET pickup_confirmed_at = COALESCE(pickup_confirmed_at, ?) "
                "WHERE id = ? AND status = 'started' AND attempt = ? AND pickup_confirmed_at IS NULL",
                (ts, task_id, expected_attempt),
            )
            return cur.rowcount > 0

    def mark_suspended_parked(
        self,
        task_id: str,
        *,
        expected_attempt: int,
        now: float | None = None,
    ) -> bool:
        """Record that a suspended task's Bridge session is parked, freeing its slot and exclusive_key."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            cur = store._conn.execute(
                "UPDATE tasks SET parked_at = COALESCE(parked_at, ?), updated_at = ? "
                "WHERE id = ? AND status = 'suspended' AND attempt = ? AND parked_at IS NULL",
                (ts, ts, task_id, expected_attempt),
            )
            return cur.rowcount > 0

    def clear_suspended_parked(
        self,
        task_id: str,
        *,
        expected_attempt: int,
        expected_attachment_id: int,
        expected_bridge_session_id: str,
        now: float | None = None,
    ) -> bool:
        """Clear a stale ``parked_at`` marker when a parked suspended session is observed live again."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            cur = store._conn.execute(
                "UPDATE tasks SET parked_at = NULL, updated_at = ? "
                "WHERE id = ? AND status = 'suspended' AND attempt = ? AND parked_at IS NOT NULL "
                "AND EXISTS ("
                "  SELECT 1 FROM task_attachments a "
                "  WHERE a.id = ? AND a.task_id = tasks.id "
                "    AND a.bridge_session_id = ? AND a.detached_at IS NULL"
                ")",
                (ts, task_id, expected_attempt, expected_attachment_id, expected_bridge_session_id),
            )
            return cur.rowcount > 0

    def mark_submitted_parked(
        self,
        task_id: str,
        *,
        expected_attempt: int,
        now: float | None = None,
    ) -> bool:
        """Record that a submitted task's retained Bridge session is parked cold while awaiting review."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            cur = store._conn.execute(
                "UPDATE tasks SET parked_at = COALESCE(parked_at, ?) "
                "WHERE id = ? AND status = 'submitted' AND require_verification = 1 "
                "AND attempt = ? AND parked_at IS NULL",
                (ts, task_id, expected_attempt),
            )
            return cur.rowcount > 0

    def clear_submitted_parked(
        self,
        task_id: str,
        *,
        expected_attempt: int,
        expected_attachment_id: int,
        expected_bridge_session_id: str,
        now: float | None = None,
    ) -> bool:
        """Clear a stale ``parked_at`` marker when a parked submitted session is observed live again."""
        _ = now
        store = cast("TaskStoreV2", self)
        with store._lock:
            # Preserve tasks.updated_at (as mark_submitted_parked and
            # reconcile_lost_submitted_attachment do) so transport bookkeeping
            # never invalidates an in-flight evaluator confirm/reject lock.
            cur = store._conn.execute(
                "UPDATE tasks SET parked_at = NULL "
                "WHERE id = ? AND status = 'submitted' AND require_verification = 1 "
                "AND attempt = ? AND parked_at IS NOT NULL "
                "AND EXISTS ("
                "  SELECT 1 FROM task_attachments a "
                "  WHERE a.id = ? AND a.task_id = tasks.id "
                "    AND a.bridge_session_id = ? AND a.detached_at IS NULL"
                ")",
                (task_id, expected_attempt, expected_attachment_id, expected_bridge_session_id),
            )
            return cur.rowcount > 0

    def restore_suspended_to_started(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        lease_seconds: float = 900.0,
        now: float | None = None,
    ) -> bool:
        """Restore a suspended task to ``started`` when Bridge still has queued undelivered work."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        lease_until = ts + max(1.0, float(lease_seconds))
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if (
                    task is None
                    or task.status is not TaskStatusV2.SUSPENDED
                    or task.attempt != expected_attempt
                ):
                    store._conn.execute("COMMIT")
                    return False
                has_att = store._conn.execute(
                    "SELECT 1 FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL LIMIT 1",
                    (task_id,),
                ).fetchone()
                if has_att is None:
                    store._conn.execute("COMMIT")
                    return False
                store._conn.execute(
                    "UPDATE tasks SET status = 'started', owner = ?, lease_until = ?, "
                    "round_started_at = ?, suspended_at = NULL, parked_at = NULL, "
                    "suspend_reason = NULL, updated_at = ? WHERE id = ?",
                    (worker, lease_until, ts, ts, task_id),
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=TaskStatusV2.SUSPENDED.value,
                    to_status=TaskStatusV2.STARTED.value,
                    worker=worker,
                    note="receiver_work_pending",
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise
