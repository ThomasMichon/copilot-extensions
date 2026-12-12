"""Atomic guarded emitter update-steering and per-task candidate digest helpers."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from fastapi import FastAPI, HTTPException

from .coordinator_task_models import EmitterSteerBody
from .identity import canonicalize_remote
from .payload import is_blob_ref
from .queue_common import CompletionOutcome, Task, WakeOperation
from .queue_execution_handoff import require_execution_admission
from .queue_producer_fences import ProducerFenceMixin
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

_STEERABLE_STATUSES = frozenset({
    Status.PROPOSED,
    Status.QUEUED,
    Status.CLAIMED,
    Status.STARTED,
    Status.SUSPENDED,
})


def resolve_task_candidate_digest(queue: TaskQueue, task: Task) -> tuple[str | None, bool]:
    """Return ``(digest, unavailable)`` for an opted-in task without raising on missing legacy blobs."""
    if task.candidate_digest:
        return task.candidate_digest, False
    if is_blob_ref(task.payload_ref):
        try:
            content = queue.read_payload(task)
        except (OSError, KeyError, ValueError, TaskError):
            return None, True
        return (
            logical_candidate_digest(payload_inline=content, payload_ref=None, prompt=task.prompt),
            False,
        )
    return (
        logical_candidate_digest(
            payload_inline=task.payload_inline,
            payload_ref=task.payload_ref,
            prompt=task.prompt,
        ),
        False,
    )


def submit_emitter_steer(
    queue: TaskQueue,
    task_id: str,
    *,
    fields: dict[str, Any],
    idempotency_key: str,
    candidate_digest: str,
    expected_candidate_digest: str,
    expected_repo: str,
    expected_source: str,
    expected_origin_ref: str,
    expected_dedup_key: str,
    sender: str | None = None,
    wake_message: str | None = None,
    prompt: str | None = None,
    payload_inline: str | None = None,
    payload_ref: str | None = None,
    update_candidate_fields: bool = False,
    now: float | None = None,
) -> Task:
    """Atomically apply a guarded, CAS-checked emitter candidate update."""
    key = idempotency_key.strip() if isinstance(idempotency_key, str) else ""
    if not key:
        raise TaskError("emitter update-steer requires a non-empty idempotency_key")
    digest = candidate_digest.strip() if isinstance(candidate_digest, str) else ""
    if not digest:
        raise TaskError("emitter update-steer requires a non-empty candidate_digest")
    expected_digest = (
        expected_candidate_digest.strip() if isinstance(expected_candidate_digest, str) else ""
    )
    if not expected_digest:
        raise TaskError("emitter update-steer requires a non-empty expected_candidate_digest")
    canon_repo = canonicalize_remote(expected_repo)
    if not (canon_repo and expected_source and expected_origin_ref and expected_dedup_key):
        raise TaskError("emitter update-steer requires complete expected emitter scope")
    normalized_prompt = "" if prompt is None else prompt
    candidate_fields: dict[str, object] | None = (
        {
            "prompt": normalized_prompt,
            "payload_inline": payload_inline,
            "payload_ref": payload_ref,
        }
        if update_candidate_fields
        else None
    )
    emitter_scope: dict[str, object] = {
        "repo": canon_repo,
        "source": expected_source,
        "origin_ref": expected_origin_ref,
        "dedup_key": expected_dedup_key,
    }
    ts = queue._now(now)
    try:
        fingerprint = steer_request_fingerprint(
            fields=fields,
            sender=sender,
            wake_requested=True,
            wake_message=wake_message,
            expected_status=None,
            expected_revision=None,
            candidate_digest=digest,
            expected_candidate_digest=expected_digest,
            emitter_scope=emitter_scope,
            candidate_fields=candidate_fields,
        )
    except SteeringError as exc:
        raise TaskError(str(exc)) from exc
    # Pre-resolve legacy baseline digest outside the SQLite writer lock.
    pre_task = queue.get(task_id)
    pre_legacy_basis: tuple[str | None, str | None, str] | None = None
    pre_legacy_digest: str | None = None
    if pre_task is not None and pre_task.candidate_digest is None:
        pre_legacy_basis = (pre_task.payload_inline, pre_task.payload_ref, pre_task.prompt)
        resolved_digest, _unavailable = resolve_task_candidate_digest(queue, pre_task)
        pre_legacy_digest = resolved_digest
    payload_json = json.dumps(fields, separators=(",", ":"))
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
        if task.status not in _STEERABLE_STATUSES:
            conn.execute("COMMIT")
            raise TaskError(
                f"cannot steer a {task.status!r} task"
                + (
                    " (use reopen_completed to re-queue it with steering)"
                    if task.status == Status.SUBMITTED
                    else ""
                )
            )
        if (
            task.kind != "finite"
            or task.repo != canon_repo
            or task.source != expected_source
            or task.origin_ref != expected_origin_ref
            or task.dedup_key != expected_dedup_key
        ):
            conn.execute("COMMIT")
            raise TaskError("emitter update does not match the original task scope")
        if (
            task.producer_fence is not None
            or ProducerFenceMixin._producer_scope_row(
                conn, repo=canon_repo, source=expected_source
            )
            is not None
            or ProducerFenceMixin._required_label_scope_rows(conn, labels=task.labels)
        ):
            conn.execute("COMMIT")
            raise TaskError("managed emitter updates require authenticated producer admission")
        if task.awaiting_steer:
            conn.execute("COMMIT")
            raise TaskError(
                f"cannot steer task {task_id!r} while operator input is pending"
            )
        if task.hold_reason is not None:
            conn.execute("COMMIT")
            raise TaskError(
                f"cannot apply emitter update while task {task_id!r} is held"
            )
        current_digest = task.candidate_digest
        if current_digest is None and pre_legacy_basis == (
            task.payload_inline,
            task.payload_ref,
            task.prompt,
        ):
            current_digest = pre_legacy_digest
        if current_digest is None:
            conn.execute("COMMIT")
            raise TaskError("task candidate baseline is unavailable; refresh and retry")
        if current_digest == digest:
            conn.execute("COMMIT")
            return task
        if current_digest != expected_digest:
            conn.execute("COMMIT")
            raise TaskError("task candidate changed; refresh and retry")

        from .core_v2.bridge_sync import (
            enqueue_core_v2_inbox_and_wake,
            format_steer_inbox_body,
            is_core_v2_managed_task,
        )
        from .queue_pool_recovery import recovery_assignment, request_recovery

        v2_managed = is_core_v2_managed_task(conn, task_id)
        pre_claim_update = bool(
            update_candidate_fields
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
        if pre_claim_update:
            inserted = conn.execute(
                "INSERT INTO task_steer"
                " (task_id, ts, fields, sender, taken, taken_at, idempotency_key, request_fingerprint)"
                " VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                (task_id, ts, payload_json, sender, ts, key, fingerprint),
            )
        else:
            inserted = conn.execute(
                "INSERT INTO task_steer"
                " (task_id, ts, fields, sender, idempotency_key, request_fingerprint)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, ts, payload_json, sender, key, fingerprint),
            )
        effective_wake_message = wake_message
        if (
            not pre_claim_update
            and update_candidate_fields
            and payload_ref is not None
            and payload_ref != task.payload_ref
        ):
            base_msg = effective_wake_message or ""
            if payload_ref not in base_msg:
                effective_wake_message = (
                    f"{base_msg}\nUpdated payload_ref: {payload_ref}".strip()
                )
        if update_candidate_fields:
            if queue._payload_needs_spill(payload_ref, payload_inline):
                spill_content = payload_inline
            conn.execute(
                "UPDATE tasks SET prompt = ?, payload_inline = ?, payload_ref = ?,"
                " candidate_digest = ?, updated_at = ? WHERE id = ?",
                (normalized_prompt, payload_inline, payload_ref, digest, ts, task_id),
            )
        else:
            conn.execute(
                "UPDATE tasks SET candidate_digest = ?, updated_at = ? WHERE id = ?",
                (digest, ts, task_id),
            )
        resumed = task.status == Status.SUSPENDED
        pool_recovery = resumed and recovery_assignment(conn, task_id) is not None
        cold_headless = bool(resumed and queue._has_headless_reservation(conn, task_id))
        core_v2_managed = (
            not pre_claim_update
            and not pool_recovery
            and not cold_headless
            and v2_managed
        )
        core_v2_inbox_id: int | None = None
        notify_owned_transition = not pre_claim_update and resumed
        if pre_claim_update:
            audit_note = (
                f"emitter candidate updated before claim{f' by {sender}' if sender else ''}"
            )
            to_status = task.status
        elif pool_recovery:
            request_recovery(
                queue,
                conn,
                cast(Task, queue._fetch(conn, task_id)),
                ts=ts,
                wake_requested=True,
                message=effective_wake_message,
            )
            wake_enqueued = True
            audit_note = f"steer submitted{f' by {sender}' if sender else ''}; recovery requested"
            to_status = task.status
        elif core_v2_managed:
            core_v2_inbox_id = enqueue_core_v2_inbox_and_wake(
                conn,
                task_id,
                body=format_steer_inbox_body(fields, message=effective_wake_message),
                kind="steer",
                sender=sender,
                ts=ts,
                wake_suspended=True,
            )
            audit_note = (
                f"steer submitted{f' by {sender}' if sender else ''}; core_v2 inbox enqueued"
            )
            to_status = Status.QUEUED if resumed else task.status
        elif cold_headless:
            conn.execute(
                "UPDATE tasks SET resume_requested = 1, updated_at = ? WHERE id = ? AND status = ?",
                (ts, task_id, Status.SUSPENDED),
            )
            audit_note = (
                f"steer submitted{f' by {sender}' if sender else ''}; resume requested for cold body"
            )
            to_status = task.status
        elif resumed:
            conn.execute(
                "UPDATE tasks SET status = ?, resume_requested = 0, lease_expires_at = ?,"
                " last_seen_at = ?, last_liveness = NULL, updated_at = ?"
                " WHERE id = ? AND status = ?",
                (
                    Status.STARTED,
                    ts + queue.lease_seconds,
                    ts,
                    ts,
                    task_id,
                    Status.SUSPENDED,
                ),
            )
            audit_note = f"steer submitted{f' by {sender}' if sender else ''}; resumed"
            to_status = Status.STARTED
        else:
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
            and not cold_headless
            and not pool_recovery
            and not core_v2_managed
            and result is not None
            and result.owner
            and result.owner_session_id is not None
        ):
            wake = queue._enqueue_wake(conn, result, message=effective_wake_message, ts=ts)
            wake_enqueued = True
            result = queue._fetch(conn, task_id)
        if result is None:
            raise TaskError(f"no such task {task_id!r}")
        wake_status = (
            "pre_claim_updated" if pre_claim_update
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
        request_id = body.idempotency_key.strip()
        message = steer_wake_message(task_id, body.message)
        task = guard(
            lambda: queue.submit_emitter_steer(
                task_id,
                fields=body.fields,
                idempotency_key=request_id,
                candidate_digest=body.candidate_digest,
                expected_candidate_digest=body.expected_candidate_digest,
                expected_repo=body.expected_repo,
                expected_source=body.expected_source,
                expected_origin_ref=body.expected_origin_ref,
                expected_dedup_key=body.expected_dedup_key,
                sender=body.sender,
                wake_message=message,
                prompt=body.prompt,
                payload_inline=body.payload_inline,
                payload_ref=body.payload_ref,
                update_candidate_fields=body.update_candidate_fields,
            ),
            "task.steer",
        )
        try:
            receipt = queue.steer_receipt(task_id, request_id)
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            **task,
            "steer_receipt": receipt,
            "steer_woken": None,
            "steer_wake_status": (
                receipt["wake_status"] if receipt is not None else "already_applied"
            ),
        }
