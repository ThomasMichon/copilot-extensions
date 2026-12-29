"""Durable cooperative runtime & guidance refresh transitions for ``TaskStoreV2``."""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from .bridge_sync import is_core_v2_managed_task
from .models import (
    LeaseOwnershipError,
    RefreshRequestV2,
    TaskRecordV2,
    TaskStatusV2,
    TaskStoreError,
)

from .store_refresh_helpers import (
    ACTIVE_REFRESH_PHASES as ACTIVE_REFRESH_PHASES,
    DEFAULT_REFRESH_GRACE_SECONDS as DEFAULT_REFRESH_GRACE_SECONDS,
    _row_to_refresh,
    active_attachment_matches,
    cancel_refresh_request_locked,
    format_cooperative_refresh_nudge as format_cooperative_refresh_nudge,
    has_update_refresh_barrier as has_update_refresh_barrier,
    require_supervisor_refresh_support,
    settle_refresh_on_resume_locked as settle_refresh_on_resume_locked,
    verify_task_incarnation_locked,
)

if TYPE_CHECKING:
    from .store import TaskStoreV2


class _StoreRefreshMixin:
    """Durable Pass-1 cooperative refresh state transitions on ``TaskStoreV2``."""

    def get_refresh_request(self, task_id: str) -> RefreshRequestV2 | None:
        store = cast("TaskStoreV2", self)
        with store._lock:
            row = store._conn.execute(
                "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            return _row_to_refresh(row) if row is not None else None

    def record_supervisor_capability(
        self,
        supervisor_id: str,
        *,
        supports_cooperative_refresh: bool = True,
        lease_horizon: float | None = None,
        now: float | None = None,
    ) -> None:
        """Advertise that ``supervisor_id`` supports cooperative Pass-1 refresh reconciliation."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                store._conn.execute(
                    "INSERT INTO v2_supervisor_capabilities "
                    "(supervisor_id, supports_cooperative_refresh, last_lease_until, updated_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(supervisor_id) DO UPDATE SET "
                    "supports_cooperative_refresh = excluded.supports_cooperative_refresh, "
                    "last_lease_until = COALESCE(excluded.last_lease_until, v2_supervisor_capabilities.last_lease_until), "
                    "updated_at = excluded.updated_at",
                    (supervisor_id, 1 if supports_cooperative_refresh else 0, lease_horizon, ts),
                )
                store._conn.execute("COMMIT")
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def has_active_refresh(self, task_id: str) -> bool:
        req = self.get_refresh_request(task_id)
        return req is not None and req.phase in ACTIVE_REFRESH_PHASES

    def preview_cooperative_refresh(
        self,
        task_id: str,
        *,
        reason: str = "runtime/guidance refresh",
        grace_seconds: float = DEFAULT_REFRESH_GRACE_SECONDS,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Side-effect-free dry-run preview validating whether Pass-1 refresh can be admitted."""
        if not math.isfinite(grace_seconds) or grace_seconds <= 0:
            raise TaskStoreError("grace_seconds must be a positive finite number")
        cleaned_reason = reason.strip() or "runtime/guidance refresh"
        store = cast("TaskStoreV2", self)
        with store._lock:
            task = store._select_task(task_id)
            if task is None:
                raise KeyError(f"Task {task_id!r} not found")
            if not is_core_v2_managed_task(store._conn, task_id):
                raise TaskStoreError(
                    f"Task {task_id!r} is not V2-managed or retains legacy custody; "
                    "refusing cooperative refresh"
                )
            existing_row = store._conn.execute(
                "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            if existing_row is not None:
                existing = _row_to_refresh(existing_row)
                if request_id is not None and existing.request_id == request_id:
                    return {"dry_run": True, "would_request": False, "idempotent_replay": True, **existing.to_dict()}
                if existing.phase in ACTIVE_REFRESH_PHASES:
                    raise TaskStoreError(
                        f"Task {task_id!r} already has an active refresh "
                        f"{existing.request_id!r} (phase={existing.phase!r})"
                    )
            if task.status is not TaskStatusV2.STARTED:
                raise TaskStoreError(
                    f"Task {task_id!r} must be started for cooperative refresh "
                    f"(got {task.status.value!r})"
                )
            if task.hold_reason is not None:
                raise TaskStoreError(
                    f"Task {task_id!r} is held ({task.hold_reason!r}); refusing refresh"
                )
            require_supervisor_refresh_support(store._conn, task)
            att_row = store._conn.execute(
                "SELECT id, bridge_session_id, worktree_id FROM task_attachments "
                "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if att_row is None or not str(att_row["bridge_session_id"] or "").strip():
                raise TaskStoreError(
                    f"Task {task_id!r} has no active bridge session attachment"
                )
            return {
                "dry_run": True,
                "would_request": True,
                "task_id": task_id,
                "request_id": (request_id or "").strip() or None,
                "attachment_id": int(att_row["id"]),
                "bridge_session_id": str(att_row["bridge_session_id"]),
                "worktree_id": str(att_row["worktree_id"]) if att_row["worktree_id"] is not None else None,
                "attempt": task.attempt,
                "pass_num": 1,
                "reason": cleaned_reason,
                "grace_seconds": float(grace_seconds),
            }

    def request_cooperative_refresh(
        self,
        task_id: str,
        *,
        reason: str = "runtime/guidance refresh",
        grace_seconds: float = DEFAULT_REFRESH_GRACE_SECONDS,
        request_id: str | None = None,
        sender: str = "operator",
        now: float | None = None,
    ) -> RefreshRequestV2:
        """Record a Pass-1 cooperative refresh request and enqueue one nudge prompt."""
        if not math.isfinite(grace_seconds) or grace_seconds <= 0:
            raise TaskStoreError("grace_seconds must be a positive finite number")
        cleaned_reason = reason.strip() or "runtime/guidance refresh"
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if not is_core_v2_managed_task(store._conn, task_id):
                    raise TaskStoreError(
                        f"Task {task_id!r} is not V2-managed or retains legacy custody; "
                        "refusing cooperative refresh"
                    )
                existing_row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if existing_row is not None:
                    existing = _row_to_refresh(existing_row)
                    if request_id is not None and existing.request_id == request_id:
                        store._conn.execute("COMMIT")
                        return existing
                    if existing.phase in ACTIVE_REFRESH_PHASES:
                        raise TaskStoreError(
                            f"Task {task_id!r} already has an active refresh "
                            f"{existing.request_id!r} (phase={existing.phase!r})"
                        )
                    store._conn.execute(
                        "DELETE FROM v2_task_refresh_requests WHERE task_id = ?",
                        (task_id,),
                    )
                if task.status is not TaskStatusV2.STARTED:
                    raise TaskStoreError(
                        f"Task {task_id!r} must be started for cooperative refresh "
                        f"(got {task.status.value!r})"
                    )
                if task.hold_reason is not None:
                    raise TaskStoreError(
                        f"Task {task_id!r} is held ({task.hold_reason!r}); refusing refresh"
                    )
                require_supervisor_refresh_support(store._conn, task)
                att_row = store._conn.execute(
                    "SELECT id, bridge_session_id, worktree_id FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if att_row is None or not str(att_row["bridge_session_id"] or "").strip():
                    raise TaskStoreError(
                        f"Task {task_id!r} has no active bridge session attachment"
                    )
                req_id = (request_id or "").strip() or uuid.uuid4().hex[:16]
                nudge_body = format_cooperative_refresh_nudge(
                    task_id,
                    request_id=req_id,
                    reason=cleaned_reason,
                    grace_seconds=grace_seconds,
                )
                cur = store._conn.execute(
                    "INSERT INTO task_inbox (task_id, kind, sender, body, created_at) "
                    "VALUES (?, 'refresh', ?, ?, ?)",
                    (task_id, sender, nudge_body, ts),
                )
                nudge_inbox_id = int(cur.lastrowid or 0)
                store._conn.execute(
                    "INSERT INTO v2_task_refresh_requests ("
                    "  task_id, request_id, attachment_id, bridge_session_id, worktree_id, "
                    "  attempt, pass_num, phase, reason, requested_at, grace_seconds, "
                    "  grace_deadline_at, nudge_inbox_id, nudge_delivered_at, acked_at, "
                    "  parked_at, sync_result_json, resume_inbox_id, hold_detail, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, 1, 'nudge_pending', ?, ?, ?, NULL, ?, "
                    "  NULL, NULL, NULL, NULL, NULL, NULL, ?)",
                    (
                        task_id,
                        req_id,
                        int(att_row["id"]),
                        str(att_row["bridge_session_id"]),
                        str(att_row["worktree_id"]) if att_row["worktree_id"] is not None else None,
                        task.attempt,
                        cleaned_reason,
                        ts,
                        float(grace_seconds),
                        nudge_inbox_id,
                        ts,
                    ),
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=task.status.value,
                    worker=sender,
                    note=f"refresh_requested:{req_id}:{cleaned_reason}",
                )
                row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                store._conn.execute("COMMIT")
                assert row is not None
                return _row_to_refresh(row)
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def mark_refresh_nudge_delivered(
        self,
        task_id: str,
        *,
        request_id: str,
        now: float | None = None,
    ) -> RefreshRequestV2 | None:
        """Start the cooperative grace deadline once the refresh nudge is confirmed delivered."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ? AND request_id = ?",
                    (task_id, request_id),
                ).fetchone()
                if row is None:
                    store._conn.execute("COMMIT")
                    return None
                req = _row_to_refresh(row)
                if req.phase != "nudge_pending":
                    store._conn.execute("COMMIT")
                    return req
                deadline = ts + req.grace_seconds
                store._conn.execute(
                    "UPDATE v2_task_refresh_requests SET phase = 'nudge_sent', "
                    "nudge_delivered_at = ?, grace_deadline_at = ?, updated_at = ? "
                    "WHERE task_id = ? AND request_id = ? AND phase = 'nudge_pending'",
                    (ts, deadline, ts, task_id, request_id),
                )
                updated = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                store._conn.execute("COMMIT")
                return _row_to_refresh(updated) if updated is not None else None
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def acknowledge_refresh_update(
        self,
        task_id: str,
        worker: str | None = None,
        *,
        refresh_id: str,
        reason: str = "ready for runtime/guidance refresh",
        expected_attempt: int | None = None,
        expected_attachment_id: int | None = None,
        expected_owner: str | None = None,
        expected_owner_session_id: str | None = None,
        expected_generation: int | None = None,
        now: float | None = None,
    ) -> tuple[TaskRecordV2, RefreshRequestV2]:
        """Atomically acknowledge a Pass-1 refresh and suspend the task on ``MonitorKind.UPDATE``."""
        cleaned_refresh = refresh_id.strip()
        if not cleaned_refresh:
            raise TaskStoreError("refresh_id is required to acknowledge suspend-for-update")
        cleaned_reason = reason.strip() or "ready for runtime/guidance refresh"
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if not is_core_v2_managed_task(store._conn, task_id):
                    raise TaskStoreError(
                        f"Task {task_id!r} is not V2-managed; cannot acknowledge update"
                    )
                verify_task_incarnation_locked(
                    store._conn,
                    task_id,
                    expected_owner=expected_owner,
                    expected_owner_session_id=expected_owner_session_id,
                    expected_generation=expected_generation,
                )
                req_row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                if req_row is None:
                    raise TaskStoreError(
                        f"Task {task_id!r} has no active refresh request to acknowledge"
                    )
                req = _row_to_refresh(req_row)
                if req.request_id != cleaned_refresh:
                    raise LeaseOwnershipError(
                        f"Stale refresh_id {cleaned_refresh!r} for task {task_id!r} "
                        f"(active {req.request_id!r})"
                    )
                if task.attempt != req.attempt or (
                    expected_attempt is not None and task.attempt != expected_attempt
                ):
                    raise LeaseOwnershipError(
                        f"Stale attempt for task {task_id!r} "
                        f"(task={task.attempt}, refresh={req.attempt}, expected={expected_attempt})"
                    )
                if not active_attachment_matches(
                    store._conn,
                    task_id,
                    req,
                    expected_attachment_id=expected_attachment_id,
                ):
                    raise LeaseOwnershipError(
                        f"Active attachment changed for task {task_id!r}; refusing update ack"
                    )
                if (
                    req.phase in {"awaiting_park", "syncing_worktree"}
                    and task.status is TaskStatusV2.SUSPENDED
                    and task.monitor_kind == "update"
                ):
                    store._conn.execute("COMMIT")
                    return task, req
                if req.phase not in {"nudge_pending", "nudge_sent"}:
                    raise TaskStoreError(
                        f"Refresh {cleaned_refresh!r} for task {task_id!r} cannot be "
                        f"acknowledged from phase {req.phase!r}"
                    )
                if task.status is not TaskStatusV2.STARTED:
                    raise TaskStoreError(
                        f"Task {task_id!r} must be started to suspend for update "
                        f"(got {task.status.value!r})"
                    )
                if task.hold_reason is not None:
                    raise TaskStoreError(
                        f"Task {task_id!r} is held ({task.hold_reason!r}); refusing update ack"
                    )
                unconsumed_other = store._conn.execute(
                    "SELECT 1 FROM task_inbox "
                    "WHERE task_id = ? AND consumed_at IS NULL AND kind != 'refresh' LIMIT 1",
                    (task_id,),
                ).fetchone()
                if unconsumed_other is not None:
                    raise TaskStoreError(
                        f"Task {task_id!r} has unconsumed non-refresh inbox work; "
                        "handle pending steering before suspending for update"
                    )
                clear_pending_nudge = False
                if task.pending_delivery_key is not None:
                    if (
                        req.nudge_inbox_id is not None
                        and task.pending_delivery_inbox_ids
                        and set(task.pending_delivery_inbox_ids) <= {req.nudge_inbox_id}
                    ):
                        clear_pending_nudge = True
                    else:
                        raise TaskStoreError(
                            f"Task {task_id!r} has unrelated in-flight delivery "
                            f"{task.pending_delivery_key!r}; wait for it to settle before suspend"
                        )
                if req.nudge_inbox_id is not None:
                    store._conn.execute(
                        "UPDATE task_inbox SET consumed_at = COALESCE(consumed_at, ?), "
                        "consumed_by = COALESCE(consumed_by, ?) "
                        "WHERE id = ?",
                        (ts, worker or "worker", req.nudge_inbox_id),
                    )
                clear_delivery_sql = (
                    ", pending_delivery_key = NULL, pending_delivery_prompt = NULL, "
                    "pending_delivery_inbox_ids = NULL, pending_launch_attempted = 0"
                    if clear_pending_nudge
                    else ""
                )
                store._conn.execute(
                    "UPDATE tasks SET status = 'suspended', lease_until = NULL, "
                    "suspended_at = ?, suspend_reason = 'update', parked_at = NULL, "
                    "monitor_kind = 'update', monitor_not_before = NULL"
                    f"{clear_delivery_sql}, updated_at = ? WHERE id = ?",
                    (ts, ts, task_id),
                )
                store._sync_legacy_task_fields_locked(task_id, lease_expires_at=None)
                store._conn.execute(
                    "UPDATE v2_task_refresh_requests SET phase = 'awaiting_park', "
                    "acked_at = ?, updated_at = ? WHERE task_id = ? AND request_id = ?",
                    (ts, ts, task_id, cleaned_refresh),
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=TaskStatusV2.STARTED.value,
                    to_status=TaskStatusV2.SUSPENDED.value,
                    worker=worker or task.owner,
                    note=f"suspend_for_update:{cleaned_refresh}:{cleaned_reason}",
                )
                updated_task = store._select_task(task_id)
                updated_req_row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                store._conn.execute("COMMIT")
                assert updated_task is not None and updated_req_row is not None
                return updated_task, _row_to_refresh(updated_req_row)
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def mark_refresh_parked(
        self,
        task_id: str,
        *,
        request_id: str,
        expected_claim_token: str | None = None,
        expected_attachment_id: int | None = None,
        expected_bridge_session_id: str | None = None,
        expected_attempt: int | None = None,
        now: float | None = None,
    ) -> RefreshRequestV2 | None:
        """Record confirmed Bridge session retirement (``stopped``) and enter workspace sync."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ? AND request_id = ?",
                    (task_id, request_id),
                ).fetchone()
                if task is None or row is None:
                    store._conn.execute("COMMIT")
                    return None
                req = _row_to_refresh(row)
                if req.phase == "syncing_worktree":
                    store._conn.execute("COMMIT")
                    return req
                if (
                    req.phase != "awaiting_park"
                    or task.status is not TaskStatusV2.SUSPENDED
                    or task.monitor_kind != "update"
                    or task.hold_reason is not None
                    or task.attempt != req.attempt
                    or (expected_attempt is not None and task.attempt != expected_attempt)
                    or not active_attachment_matches(
                        store._conn,
                        task_id,
                        req,
                        expected_attachment_id=expected_attachment_id,
                        expected_bridge_session_id=expected_bridge_session_id,
                    )
                ):
                    store._conn.execute("COMMIT")
                    return None
                existing_token = row["sync_claim_token"]
                existing_exp = row["sync_claim_expires_at"]
                if expected_claim_token is not None:
                    if str(existing_token or "") != expected_claim_token:
                        store._conn.execute("COMMIT")
                        return None
                elif (
                    existing_token is not None
                    and existing_exp is not None
                    and float(existing_exp) > ts
                ):
                    store._conn.execute("COMMIT")
                    return None
                store._conn.execute(
                    "UPDATE tasks SET parked_at = COALESCE(parked_at, ?), updated_at = ? "
                    "WHERE id = ?",
                    (ts, ts, task_id),
                )
                store._conn.execute(
                    "UPDATE v2_task_refresh_requests SET phase = 'syncing_worktree', "
                    "parked_at = ?, updated_at = ? WHERE task_id = ? AND request_id = ?",
                    (ts, ts, task_id, request_id),
                )
                updated = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                store._conn.execute("COMMIT")
                return _row_to_refresh(updated) if updated is not None else None
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def _claim_refresh_phase(
        self,
        task_id: str,
        *,
        request_id: str,
        phase: str,
        owner: str,
        lease_seconds: float,
        existing_claim_token: str | None = None,
        expected_attachment_id: int | None = None,
        expected_bridge_session_id: str | None = None,
        expected_attempt: int | None = None,
        now: float | None = None,
    ) -> str | None:
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        expires = ts + max(5.0, float(lease_seconds))
        token = uuid.uuid4().hex
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ? AND request_id = ?",
                    (task_id, request_id),
                ).fetchone()
                if task is None or row is None:
                    store._conn.execute("COMMIT")
                    return None
                req = _row_to_refresh(row)
                if (
                    req.phase != phase
                    or task.status is not TaskStatusV2.SUSPENDED
                    or task.monitor_kind != "update"
                    or task.hold_reason is not None
                    or task.attempt != req.attempt
                    or (expected_attempt is not None and task.attempt != expected_attempt)
                    or not active_attachment_matches(
                        store._conn,
                        task_id,
                        req,
                        expected_attachment_id=expected_attachment_id,
                        expected_bridge_session_id=expected_bridge_session_id,
                    )
                ):
                    store._conn.execute("COMMIT")
                    return None
                existing_token = row["sync_claim_token"]
                existing_exp = row["sync_claim_expires_at"]
                if (
                    existing_token is not None
                    and existing_exp is not None
                    and float(existing_exp) > ts
                    and (existing_claim_token is None or str(existing_token) != existing_claim_token)
                ):
                    store._conn.execute("COMMIT")
                    return None
                store._conn.execute(
                    "UPDATE v2_task_refresh_requests SET sync_claim_owner = ?, "
                    "sync_claim_token = ?, sync_claim_expires_at = ?, updated_at = ? "
                    "WHERE task_id = ? AND request_id = ? AND phase = ?",
                    (owner, token, expires, ts, task_id, request_id, phase),
                )
                store._conn.execute("COMMIT")
                return token
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def claim_refresh_park(
        self,
        task_id: str,
        *,
        request_id: str,
        owner: str,
        expected_attachment_id: int,
        expected_bridge_session_id: str,
        expected_attempt: int,
        lease_seconds: float = 60.0,
        now: float | None = None,
    ) -> str | None:
        """Atomically revalidate request/attachment/attempt and claim exclusive park ownership."""
        return self._claim_refresh_phase(
            task_id,
            request_id=request_id,
            phase="awaiting_park",
            owner=owner,
            lease_seconds=lease_seconds,
            expected_attachment_id=expected_attachment_id,
            expected_bridge_session_id=expected_bridge_session_id,
            expected_attempt=expected_attempt,
            now=now,
        )

    def release_refresh_claim(
        self,
        task_id: str,
        *,
        request_id: str,
        claim_token: str,
        now: float | None = None,
    ) -> bool:
        """Release an active refresh execution lease after a deferred/failed RPC."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = store._conn.execute(
                    "UPDATE v2_task_refresh_requests SET sync_claim_owner = NULL, "
                    "sync_claim_token = NULL, sync_claim_expires_at = NULL, updated_at = ? "
                    "WHERE task_id = ? AND request_id = ? AND sync_claim_token = ?",
                    (ts, task_id, request_id, claim_token),
                )
                store._conn.execute("COMMIT")
                return cur.rowcount > 0
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def claim_refresh_sync(
        self,
        task_id: str,
        *,
        request_id: str,
        owner: str,
        lease_seconds: float = 120.0,
        existing_claim_token: str | None = None,
        now: float | None = None,
    ) -> str | None:
        """Atomically claim crash-recoverable exclusive ownership of workspace sync-and-wake."""
        return self._claim_refresh_phase(
            task_id,
            request_id=request_id,
            phase="syncing_worktree",
            owner=owner,
            lease_seconds=lease_seconds,
            existing_claim_token=existing_claim_token,
            now=now,
        )

    def complete_refresh_sync_and_wake(
        self,
        task_id: str,
        *,
        request_id: str,
        sync_result: Mapping[str, Any],
        resume_message: str,
        expected_sync_claim_token: str | None = None,
        now: float | None = None,
    ) -> tuple[TaskRecordV2, RefreshRequestV2] | None:
        """Atomically record accepted sync, enqueue one resume message, clear monitor, and queue."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        encoded_sync = json.dumps(dict(sync_result), sort_keys=True, separators=(",", ":"))
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ? AND request_id = ?",
                    (task_id, request_id),
                ).fetchone()
                if task is None or row is None:
                    store._conn.execute("COMMIT")
                    return None
                req = _row_to_refresh(row)
                if req.phase == "resuming":
                    store._conn.execute("COMMIT")
                    return task, req
                if (
                    req.phase != "syncing_worktree"
                    or task.status is not TaskStatusV2.SUSPENDED
                    or task.monitor_kind != "update"
                    or task.hold_reason is not None
                    or task.attempt != req.attempt
                ):
                    store._conn.execute("COMMIT")
                    return None
                if (
                    expected_sync_claim_token is not None
                    and str(row["sync_claim_token"] or "") != expected_sync_claim_token
                ):
                    store._conn.execute("COMMIT")
                    return None
                if not active_attachment_matches(store._conn, task_id, req):
                    store._conn.execute("COMMIT")
                    return None
                cur = store._conn.execute(
                    "INSERT INTO task_inbox (task_id, kind, sender, body, created_at) "
                    "VALUES (?, 'resume', 'agent-dispatch-refresh', ?, ?)",
                    (task_id, resume_message, ts),
                )
                resume_inbox_id = int(cur.lastrowid or 0)
                # Deliberately preserve ``parked_at`` until ``start_resumed_task()`` clears it
                # after capacity-gated admission, and leave ``resume_started_at = NULL`` until
                # ``claim_next()`` admits the task so capacity waiting never triggers round timeouts.
                store._conn.execute(
                    "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                    "suspended_at = NULL, suspend_reason = NULL, monitor_kind = NULL, "
                    "monitor_not_before = NULL, round_started_at = NULL, claimed_at = NULL, "
                    "resume_started_at = NULL, pickup_confirmed_at = NULL, not_before = 0.0, "
                    "updated_at = ? WHERE id = ?",
                    (ts, task_id),
                )
                store._sync_legacy_task_fields_locked(task_id, lease_expires_at=None)
                store._conn.execute(
                    "UPDATE v2_task_refresh_requests SET phase = 'resuming', "
                    "sync_result_json = ?, resume_inbox_id = ?, sync_claim_owner = NULL, "
                    "sync_claim_token = NULL, sync_claim_expires_at = NULL, updated_at = ? "
                    "WHERE task_id = ? AND request_id = ?",
                    (encoded_sync, resume_inbox_id, ts, task_id, request_id),
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=TaskStatusV2.SUSPENDED.value,
                    to_status=TaskStatusV2.QUEUED.value,
                    worker="agent-dispatch-refresh",
                    note=f"refresh_ready_to_resume:{request_id}",
                )
                updated_task = store._select_task(task_id)
                updated_req_row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                store._conn.execute("COMMIT")
                assert updated_task is not None and updated_req_row is not None
                return updated_task, _row_to_refresh(updated_req_row)
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def mark_refresh_resumed(
        self,
        task_id: str,
        *,
        request_id: str,
        now: float | None = None,
    ) -> RefreshRequestV2 | None:
        """Mark a refresh request completed once fresh launch and resume delivery settle."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ? AND request_id = ?",
                    (task_id, request_id),
                ).fetchone()
                if row is None:
                    store._conn.execute("COMMIT")
                    return None
                req = _row_to_refresh(row)
                if req.phase != "resuming":
                    store._conn.execute("COMMIT")
                    return req
                store._conn.execute(
                    "UPDATE v2_task_refresh_requests SET phase = 'completed', updated_at = ? "
                    "WHERE task_id = ? AND request_id = ?",
                    (ts, task_id, request_id),
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=TaskStatusV2.STARTED.value,
                    to_status=TaskStatusV2.STARTED.value,
                    worker="agent-dispatch-refresh",
                    note=f"refresh_completed:{request_id}",
                )
                updated = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                store._conn.execute("COMMIT")
                return _row_to_refresh(updated) if updated is not None else None
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def expire_refresh_grace(
        self,
        task_id: str,
        *,
        request_id: str,
        detail: str = "cooperative refresh grace deadline elapsed without acknowledgment",
        now: float | None = None,
    ) -> RefreshRequestV2 | None:
        """Mark an unacknowledged cooperative refresh expired without terminating the worker."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ? AND request_id = ?",
                    (task_id, request_id),
                ).fetchone()
                if row is None:
                    store._conn.execute("COMMIT")
                    return None
                req = _row_to_refresh(row)
                if req.phase != "nudge_sent":
                    store._conn.execute("COMMIT")
                    return req
                store._conn.execute(
                    "UPDATE v2_task_refresh_requests SET phase = 'expired', "
                    "hold_detail = ?, updated_at = ? WHERE task_id = ? AND request_id = ?",
                    (detail, ts, task_id, request_id),
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=TaskStatusV2.STARTED.value,
                    to_status=TaskStatusV2.STARTED.value,
                    worker="agent-dispatch-refresh",
                    note=f"refresh_expired:{request_id}:{detail}",
                )
                updated = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                store._conn.execute("COMMIT")
                return _row_to_refresh(updated) if updated is not None else None
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def hold_refresh_failure(
        self,
        task_id: str,
        *,
        request_id: str,
        hold_reason: str,
        detail: str,
        expected_sync_claim_token: str | None = None,
        now: float | None = None,
    ) -> tuple[TaskRecordV2, RefreshRequestV2] | None:
        """Hold a suspended refresh task cleanly when workspace sync or retirement cannot verify."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ? AND request_id = ?",
                    (task_id, request_id),
                ).fetchone()
                if task is None or row is None:
                    store._conn.execute("COMMIT")
                    return None
                req = _row_to_refresh(row)
                if (
                    req.phase not in {"awaiting_park", "syncing_worktree"}
                    or task.status is not TaskStatusV2.SUSPENDED
                    or task.monitor_kind != "update"
                    or task.attempt != req.attempt
                ):
                    store._conn.execute("COMMIT")
                    return None
                if (
                    expected_sync_claim_token is not None
                    and str(row["sync_claim_token"] or "") != expected_sync_claim_token
                ):
                    store._conn.execute("COMMIT")
                    return None
                if not active_attachment_matches(store._conn, task_id, req):
                    store._conn.execute("COMMIT")
                    return None
                # Preserve any pre-existing operator hold reason and keep ``phase`` in its
                # retryable state (``awaiting_park``/``syncing_worktree``) so clearing the hold
                # after operator repair automatically resumes sync without letting steers bypass it.
                store._conn.execute(
                    "UPDATE tasks SET hold_reason = COALESCE(hold_reason, ?), updated_at = ? "
                    "WHERE id = ?",
                    (hold_reason, ts, task_id),
                )
                store._conn.execute(
                    "UPDATE v2_task_refresh_requests SET hold_detail = ?, "
                    "sync_claim_owner = NULL, sync_claim_token = NULL, "
                    "sync_claim_expires_at = NULL, updated_at = ? "
                    "WHERE task_id = ? AND request_id = ?",
                    (detail, ts, task_id, request_id),
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=task.status.value,
                    worker="agent-dispatch-refresh",
                    note=f"refresh_held:{request_id}:{hold_reason}",
                )
                updated_task = store._select_task(task_id)
                updated_req_row = store._conn.execute(
                    "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
                    (task_id,),
                ).fetchone()
                store._conn.execute("COMMIT")
                assert updated_task is not None and updated_req_row is not None
                return updated_task, _row_to_refresh(updated_req_row)
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def cancel_refresh_request(
        self,
        task_id: str,
        *,
        reason: str,
        expected_request_id: str | None = None,
        expected_attachment_id: int | None = None,
        expected_bridge_session_id: str | None = None,
        expected_attempt: int | None = None,
        only_if_binding_mismatched: bool = False,
        only_if_task_concluded: bool = False,
        now: float | None = None,
    ) -> bool:
        """Cancel an active refresh request after atomically verifying binding expectations."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                cancelled = cancel_refresh_request_locked(
                    store,
                    task_id,
                    reason=reason,
                    expected_request_id=expected_request_id,
                    expected_attachment_id=expected_attachment_id,
                    expected_bridge_session_id=expected_bridge_session_id,
                    expected_attempt=expected_attempt,
                    only_if_binding_mismatched=only_if_binding_mismatched,
                    only_if_task_concluded=only_if_task_concluded,
                    ts=ts,
                )
                store._conn.execute("COMMIT")
                return cancelled
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise
