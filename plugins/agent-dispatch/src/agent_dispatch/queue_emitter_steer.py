"""Atomic guarded emitter update-steering and per-task candidate digest helpers."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from fastapi import FastAPI, HTTPException

from .coordinator_task_models import EmitterSteerBody
from .payload import is_blob_ref
from .queue_execution_handoff import require_execution_admission
from .queue_common import CompletionOutcome, Task, WakeOperation
from .queue_records import Status, TaskError
from .steering import (
    SteeringError,
    logical_candidate_digest,
    steer_request_fingerprint,
    steer_wake_message,
)

if TYPE_CHECKING:
    from .queue import TaskQueue

log = logging.getLogger(__name__)


def resolve_task_candidate_digest(queue: TaskQueue, task: Task) -> str:
    """Return a task's persisted candidate digest, falling back for pre-migration rows."""
    if task.candidate_digest:
        return task.candidate_digest
    if is_blob_ref(task.payload_ref):
        return logical_candidate_digest(
            payload_inline=queue.read_payload(task),
            payload_ref=None,
            prompt=task.prompt,
        )
    return logical_candidate_digest(
        payload_inline=task.payload_inline,
        payload_ref=task.payload_ref,
        prompt=task.prompt,
    )


def submit_emitter_steer(
    queue: TaskQueue,
    task_id: str,
    *,
    fields: dict[str, Any],
    idempotency_key: str,
    candidate_digest: str,
    sender: str | None = None,
    wake_message: str | None = None,
    prompt: str | None = None,
    payload_inline: str | None = None,
    payload_ref: str | None = None,
    update_pre_claim_candidate: bool = False,
    now: float | None = None,
) -> Task:
    """Atomically apply an idempotent emitter update-steer and record its candidate digest.

    Always refuses tasks with pending operator input (``awaiting_steer``).
    For unclaimed ``proposed``/``queued`` tasks when ``update_pre_claim_candidate``
    is set, updates ``prompt``/``payload_inline``/``payload_ref`` in place so the
    first Core V2 launch consumes the updated candidate directly.
    """
    key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    if not key:
        raise TaskError("emitter update-steer requires a non-empty idempotency_key")
    digest = candidate_digest.strip() if isinstance(candidate_digest, str) else ""
    if not digest:
        raise TaskError("emitter update-steer requires a non-empty candidate_digest")
    normalized_prompt = "" if prompt is None else prompt
    pre_claim_candidate: dict[str, object] | None = (
        {
            "prompt": normalized_prompt,
            "payload_inline": payload_inline,
            "payload_ref": payload_ref,
        }
        if update_pre_claim_candidate
        else None
    )
    ts = queue._now(now)
    try:
        fingerprint = steer_request_fingerprint(
            fields=fields,
            sender=sender,
            wake_requested=True,
            wake_message=wake_message,
            expected_status=None,
            expected_revision=None,
            reject_awaiting_steer=True,
            candidate_digest=digest,
            pre_claim_candidate=pre_claim_candidate,
        )
    except SteeringError as exc:
        raise TaskError(str(exc)) from exc
    payload = json.dumps(fields, separators=(",", ":"))
    wake_enqueued = False
    notify_owned_transition = False
    spill_content: str | None = None
    with queue._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        duplicate = conn.execute(
            "SELECT request_fingerprint FROM task_steer"
            " WHERE task_id = ? AND idempotency_key = ?",
            (task_id, key),
        ).fetchone()
        if duplicate is not None:
            if duplicate["request_fingerprint"] != fingerprint:
                conn.execute("COMMIT")
                raise TaskError(
                    "steering request key conflicts with a different or unverifiable legacy request"
                )
            existing = queue._fetch(conn, task_id)
            conn.execute("COMMIT")
            if existing is None:
                raise TaskError(f"no such task {task_id!r}")
            return existing
        task = queue._fetch(conn, task_id)
        if task is None:
            conn.execute("COMMIT")
            raise TaskError(f"no such task {task_id!r}")
        if task.status in Status.CONCLUDED:
            conn.execute("COMMIT")
            raise TaskError(
                f"cannot steer a {task.status!r} task"
                + (
                    " (use reopen_completed to re-queue it with steering)"
                    if task.status == Status.SUBMITTED
                    else ""
                )
            )
        if task.awaiting_steer:
            conn.execute("COMMIT")
            raise TaskError(
                f"cannot steer task {task_id!r} while operator input is pending"
            )
        from .core_v2.bridge_sync import (
            enqueue_core_v2_inbox_and_wake,
            format_steer_inbox_body,
            is_core_v2_managed_task,
        )
        from .queue_pool_recovery import recovery_assignment, request_recovery

        v2_managed = is_core_v2_managed_task(conn, task_id)
        pre_claim_update = bool(
            update_pre_claim_candidate
            and task.status in (Status.PROPOSED, Status.QUEUED)
            and task.attempts == 0
            and task.owner is None
            and not v2_managed
        )
        if not pre_claim_update and (
            task.status == Status.SUSPENDED
            or (task.owner and task.owner_session_id is not None)
        ):
            require_execution_admission(conn, task_id, closeout_start=True)
        inserted = conn.execute(
            "INSERT INTO task_steer"
            " (task_id, ts, fields, sender, idempotency_key, request_fingerprint)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, ts, payload, sender, key, fingerprint),
        )
        resumed = task.status == Status.SUSPENDED
        held = task.hold_reason is not None
        pool_recovery = resumed and recovery_assignment(conn, task_id) is not None
        cold_headless = bool(resumed and queue._has_headless_reservation(conn, task_id))
        core_v2_managed = (
            not pre_claim_update
            and not held
            and not pool_recovery
            and not cold_headless
            and v2_managed
        )
        core_v2_inbox_id: int | None = None
        notify_owned_transition = not pre_claim_update and resumed and not held
        if pre_claim_update:
            if queue._payload_needs_spill(payload_ref, payload_inline):
                spill_content = payload_inline
            conn.execute(
                "UPDATE tasks SET prompt = ?, payload_inline = ?, payload_ref = ?,"
                " candidate_digest = ?, updated_at = ? WHERE id = ?",
                (normalized_prompt, payload_inline, payload_ref, digest, ts, task_id),
            )
            audit_note = (
                f"emitter candidate updated before claim{f' by {sender}' if sender else ''}"
            )
            to_status = task.status
        elif pool_recovery:
            conn.execute(
                "UPDATE tasks SET candidate_digest = ?, updated_at = ? WHERE id = ?",
                (digest, ts, task_id),
            )
            if not held:
                request_recovery(
                    queue,
                    conn,
                    cast(Task, queue._fetch(conn, task_id)),
                    ts=ts,
                    wake_requested=True,
                    message=wake_message,
                )
                wake_enqueued = True
            audit_note = (
                f"steer submitted{f' by {sender}' if sender else ''}"
                f"{'; recovery held' if held else '; recovery requested'}"
            )
            to_status = task.status
        elif held:
            conn.execute(
                "UPDATE tasks SET candidate_digest = ?, updated_at = ? WHERE id = ?",
                (digest, ts, task_id),
            )
            audit_note = f"steer submitted{f' by {sender}' if sender else ''}; held"
            to_status = task.status
        elif core_v2_managed:
            core_v2_inbox_id = enqueue_core_v2_inbox_and_wake(
                conn,
                task_id,
                body=format_steer_inbox_body(fields, message=wake_message),
                kind="steer",
                sender=sender,
                ts=ts,
                wake_suspended=True,
            )
            conn.execute(
                "UPDATE tasks SET candidate_digest = ?, updated_at = ? WHERE id = ?",
                (digest, ts, task_id),
            )
            audit_note = (
                f"steer submitted{f' by {sender}' if sender else ''}; core_v2 inbox enqueued"
            )
            to_status = Status.QUEUED if resumed else task.status
        elif cold_headless:
            conn.execute(
                "UPDATE tasks SET resume_requested = 1, candidate_digest = ?,"
                " updated_at = ? WHERE id = ? AND status = ?",
                (digest, ts, task_id, Status.SUSPENDED),
            )
            audit_note = (
                f"steer submitted{f' by {sender}' if sender else ''}; resume requested for cold body"
            )
            to_status = task.status
        elif resumed:
            conn.execute(
                "UPDATE tasks SET status = ?, resume_requested = 0, lease_expires_at = ?,"
                " last_seen_at = ?, last_liveness = NULL, candidate_digest = ?,"
                " updated_at = ? WHERE id = ? AND status = ?",
                (
                    Status.STARTED,
                    ts + queue.lease_seconds,
                    ts,
                    digest,
                    ts,
                    task_id,
                    Status.SUSPENDED,
                ),
            )
            audit_note = f"steer submitted{f' by {sender}' if sender else ''}; resumed"
            to_status = Status.STARTED
        else:
            conn.execute(
                "UPDATE tasks SET candidate_digest = ?, updated_at = ? WHERE id = ?",
                (digest, ts, task_id),
            )
            audit_note = f"steer submitted{f' by {sender}' if sender else ''}"
            to_status = task.status
        queue._audit(
            conn,
            task_id,
            ts=ts,
            from_status=task.status,
            to_status=to_status,
            worker=sender,
            note=audit_note,
        )
        result = queue._fetch(conn, task_id)
        wake: WakeOperation | None = None
        if (
            not pre_claim_update
            and pool_recovery
            and result is not None
            and result.wake_operation_id is not None
        ):
            row = conn.execute(
                "SELECT * FROM wake_outbox WHERE id=?", (result.wake_operation_id,)
            ).fetchone()
            wake = WakeOperation._from_row(row) if row is not None else None
        if (
            not pre_claim_update
            and not held
            and not cold_headless
            and not pool_recovery
            and not core_v2_managed
            and result is not None
            and result.owner
            and result.owner_session_id is not None
        ):
            wake = queue._enqueue_wake(conn, result, message=wake_message, ts=ts)
            wake_enqueued = True
            result = queue._fetch(conn, task_id)
        if result is None:
            raise TaskError(f"no such task {task_id!r}")
        wake_status = (
            "pre_claim_updated" if pre_claim_update
            else "held" if held
            else "pending" if core_v2_inbox_id is not None
            else "resume_requested" if cold_headless or pool_recovery
            else wake.status if wake is not None
            else "no_owner" if not result.owner
            else "no_owner_session"
        )
        acceptance: dict[str, Any] = {
            "request_id": key,
            "request_fingerprint": fingerprint,
            "steer_id": inserted.lastrowid,
            "task_id": task_id,
            "accepted_at": ts,
            "status": result.status,
            "owner": result.owner,
            "owner_session_id": result.owner_session_id,
            "generation": result.generation,
            "steering_revision": task.steering_revision,
            "wake_status": wake_status,
            "wake_operation_id": wake.id if wake is not None else None,
            "candidate_digest": digest,
            "pre_claim_updated": pre_claim_update,
        }
        if core_v2_inbox_id is not None:
            acceptance["core_v2_inbox_id"] = core_v2_inbox_id
        conn.execute(
            "UPDATE task_steer SET acceptance = ?, wake_operation_id = ? WHERE id = ?",
            (
                json.dumps(acceptance, separators=(",", ":")),
                wake.id if wake is not None else None,
                inserted.lastrowid,
            ),
        )
        conn.execute("COMMIT")
    if spill_content is not None:
        try:
            queue._spill_committed_payload(task_id, spill_content)
        except (OSError, sqlite3.Error) as exc:
            log.warning(
                "payload spill compaction failed for updated task %s: %s",
                task_id,
                exc,
            )
        refreshed = queue.get(task_id)
        if refreshed is not None:
            result = refreshed
    if wake_enqueued:
        queue._notify_wake()
    if notify_owned_transition:
        queue._notify_owned_transition()
    return result


def register_emitter_steer_route(
    app: FastAPI,
    queue: TaskQueue,
    guard: Callable[[Callable[[], Task | CompletionOutcome], str | None], dict[str, Any]],
) -> None:
    """Mount the dedicated guarded emitter update-steer endpoint on ``app``."""

    @app.post("/tasks/{task_id}/steer/emitter")
    def emitter_steer(task_id: str, body: EmitterSteerBody) -> dict[str, Any]:
        message = steer_wake_message(task_id, body.message)
        task = guard(
            lambda: queue.submit_emitter_steer(
                task_id,
                fields=body.fields,
                idempotency_key=body.idempotency_key,
                candidate_digest=body.candidate_digest,
                sender=body.sender,
                wake_message=message,
                prompt=body.prompt,
                payload_inline=body.payload_inline,
                payload_ref=body.payload_ref,
                update_pre_claim_candidate=body.update_pre_claim_candidate,
            ),
            "task.steer",
        )
        try:
            receipt = queue.steer_receipt(task_id, body.idempotency_key)
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if receipt is None:
            raise HTTPException(
                status_code=409, detail="steering acceptance receipt is unavailable"
            )
        return {
            **task,
            "steer_receipt": receipt,
            "steer_woken": None,
            "steer_wake_status": receipt["wake_status"],
        }
