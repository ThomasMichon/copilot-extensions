"""Exact-submission rejection with same-session recovery and durable delivery."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from .producers.evaluator import Reject
from .queue_common import CompletionOutcome, _task_transition_spec
from .queue_execution_handoff import require_execution_admission
from .queue_records import SpawnState, Status, TaskError

if TYPE_CHECKING:
    from .queue import TaskQueue


class QueueSubmissionRejectionMixin:
    """Coordinator-only recovery; never reassign an evaluator's rejected work."""

    def reject_submission(
        self,
        task_id: str,
        *,
        reason: str,
        feedback: dict[str, Any] | None = None,
        expected_generation: int,
        expected_owner_session_id: str | None,
        expected_completed_by: str | None,
        expected_updated_at: float,
        now: float | None = None,
    ) -> CompletionOutcome:
        queue = cast("TaskQueue", self)
        decision = Reject(reason, feedback)
        if not expected_completed_by or not expected_owner_session_id:
            raise TaskError("submission rejection requires the exact submitting owner/session")
        ts = queue._now(now)
        allowed, to = _task_transition_spec("reject_submission")
        key = f"reject:{expected_generation}:{expected_updated_at!r}"
        with queue._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = queue._fetch(conn, task_id)
            if task is None:
                raise TaskError(f"no such task {task_id!r}")
            from .review_closeout_rejection import record

            disputed = record(queue, conn, task, decision, key, ts, generation=expected_generation,
                              native=expected_owner_session_id, worker=expected_completed_by, updated_at=expected_updated_at)
            if disputed is not None:
                conn.commit()
                return disputed
            prior = conn.execute(
                "SELECT ts, fields FROM task_steer WHERE task_id = ? AND idempotency_key = ?",
                (task_id, key),
            ).fetchone()
            if prior is not None:
                saved = json.loads(prior["fields"])["verification_rejection"]
                if (
                    saved["reason"] != decision.reason
                    or saved["feedback"] != decision.feedback
                    or task.generation != expected_generation
                    or task.updated_at != prior["ts"]
                    or not (
                        (
                            task.status == to
                            and task.owner_session_id == expected_owner_session_id
                            and task.owner == expected_completed_by
                        )
                        or (
                            task.status == Status.DEAD_LETTER
                            and task.owner is None
                            and task.owner_session_id is None
                        )
                    )
                ):
                    raise TaskError("rejected submission or recovery incarnation changed")
                conn.execute("COMMIT")
                return CompletionOutcome(task, None)
            require_execution_admission(conn, task_id)
            if (
                task.status not in allowed
                or not task.require_verification
                or task.generation != expected_generation
                or task.owner_session_id != expected_owner_session_id
                or task.completed_by != expected_completed_by
                or task.owner is not None
                or task.updated_at != expected_updated_at
            ):
                raise TaskError("submission changed while rejection was in flight")
            if task.hold_reason is not None:
                raise TaskError(f"task {task_id!r} is held; cannot recover its submission")
            from .core_v2.bridge_sync import (
                enqueue_core_v2_inbox_and_wake,
                is_core_v2_managed_task,
            )
            core_v2_managed = is_core_v2_managed_task(conn, task_id)
            if core_v2_managed:
                has_att_tbl = (
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'task_attachments' LIMIT 1"
                    ).fetchone()
                    is not None
                )
                if has_att_tbl:
                    live_att = conn.execute(
                        "SELECT 1 FROM task_attachments WHERE task_id = ? AND detached_at IS NULL LIMIT 1",
                        (task_id,),
                    ).fetchone()
                    lost_att = (
                        conn.execute(
                            "SELECT worktree_id FROM task_attachments "
                            "WHERE task_id = ? AND detach_reason = 'submitted_session_gone' "
                            "ORDER BY id DESC LIMIT 1",
                            (task_id,),
                        ).fetchone()
                        if live_att is None
                        else None
                    )
                    if live_att is None and lost_att is not None:
                        fields = {
                            "verification_rejection": {
                                "reason": decision.reason,
                                "feedback": decision.feedback,
                                "submission": {
                                    "generation": task.generation,
                                    "owner_session_id": task.owner_session_id,
                                    "updated_at": task.updated_at,
                                    "result": task.result,
                                    "result_ref": task.result_ref,
                                    "completed_by": task.completed_by,
                                    "completed_at": task.completed_at,
                                },
                            }
                        }
                        conn.execute(
                            "INSERT INTO task_steer (task_id, ts, fields, sender, idempotency_key)"
                            " VALUES (?, ?, ?, 'evaluator', ?)",
                            (task_id, ts, json.dumps(fields, separators=(",", ":")), key),
                        )
                        task_cols = {
                            str(r["name"]) for r in conn.execute("PRAGMA table_info(tasks)")
                        }
                        retained_wt = (
                            str(lost_att["worktree_id"])
                            if lost_att["worktree_id"] is not None
                            else None
                        )
                        if retained_wt is None and "pending_worktree_id" in task_cols:
                            pw = conn.execute(
                                "SELECT pending_worktree_id FROM tasks WHERE id = ?",
                                (task_id,),
                            ).fetchone()
                            if pw is not None and pw["pending_worktree_id"]:
                                retained_wt = str(pw["pending_worktree_id"])
                        dl_sets = [
                            "status = ?",
                            "owner = NULL",
                            "owner_session_id = NULL",
                            "updated_at = ?",
                            "lease_expires_at = NULL",
                            "completed_at = NULL",
                            "result = NULL",
                            "result_ref = NULL",
                            "completed_by = NULL",
                            "awaiting_steer = 0",
                            "card_draft = NULL",
                            "resume_requested = 0",
                            "monitor_kind = NULL",
                            "monitor_not_before = NULL",
                        ]
                        # Clear pending_worktree_id BEFORE transitioning to dead_letter so the
                        # terminal trigger preserves the retained workspace untouched.
                        for col, expr in (
                            ("lease_until", "NULL"),
                            ("claimed_at", "NULL"),
                            ("round_started_at", "NULL"),
                            ("resume_started_at", "NULL"),
                            ("parked_at", "NULL"),
                            ("pickup_confirmed_at", "NULL"),
                            ("not_before", "0.0"),
                            ("pending_dedup_key", "NULL"),
                            ("pending_worktree_id", "NULL"),
                            ("pending_launch_attempted", "0"),
                            ("pending_launch_prompt", "NULL"),
                            ("pending_launch_copilot_args", "NULL"),
                            ("pending_launch_worktree_dir", "NULL"),
                            ("pending_delivery_key", "NULL"),
                            ("pending_delivery_prompt", "NULL"),
                            ("pending_delivery_inbox_ids", "NULL"),
                            ("pending_closeout_delivery_key", "NULL"),
                            ("pending_closeout_delivery_prompt", "NULL"),
                            ("pending_closeout_delivery_inbox_ids", "NULL"),
                            ("execution_key", "NULL"),
                        ):
                            if col in task_cols:
                                dl_sets.append(f"{col} = {expr}")
                        conn.execute(
                            f"UPDATE tasks SET {', '.join(dl_sets)} WHERE id = ?",  # noqa: S608
                            (Status.DEAD_LETTER, ts, task_id),
                        )
                        note = (
                            f"submission rejected after session loss (retained_worktree={retained_wt}): {decision.reason}"
                            if retained_wt
                            else f"submission rejected after session loss: {decision.reason}"
                        )
                        queue._audit(
                            conn,
                            task_id,
                            ts=ts,
                            from_status=task.status,
                            to_status=Status.DEAD_LETTER,
                            worker="evaluator",
                            note=note,
                        )
                        dead = queue._fetch(conn, task_id)
                        assert dead is not None
                        conn.execute("COMMIT")
                        return CompletionOutcome(dead, None)
            if not core_v2_managed:
                retiring = conn.execute(
                    "SELECT state, release_requested, conclusion_state FROM spawn_reservations"
                    " WHERE task_id = ? ORDER BY attempt DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if retiring is not None and (
                    retiring["release_requested"] or retiring["conclusion_state"] is not None
                ):
                    raise TaskError(
                        "submitting session retirement already began; cannot recover it safely"
                    )
                if retiring is not None and retiring["state"] != SpawnState.SPAWNED:
                    raise TaskError(
                        "submitting reservation is not spawned; same-session recovery unavailable"
                    )
            if core_v2_managed:
                # Multiple concurrent V2 tasks share one supervisor_id as owner;
                # each task has its own Bridge session, so check session collision only.
                collision = conn.execute(
                    "SELECT id FROM tasks WHERE id <> ? AND status IN (?, ?, ?)"
                    " AND owner_session_id = ? LIMIT 1",
                    (
                        task_id, Status.CLAIMED, Status.STARTED, Status.SUSPENDED,
                        expected_owner_session_id,
                    ),
                ).fetchone()
            else:
                collision = conn.execute(
                    "SELECT id FROM tasks WHERE id <> ? AND status IN (?, ?, ?)"
                    " AND (owner = ? OR owner_session_id = ?) LIMIT 1",
                    (
                        task_id, Status.CLAIMED, Status.STARTED, Status.SUSPENDED,
                        expected_completed_by, expected_owner_session_id,
                    ),
                ).fetchone()
            if collision is not None:
                raise TaskError("submitting owner/session already holds other work")
            fields = {
                "verification_rejection": {
                    "reason": decision.reason,
                    "feedback": decision.feedback,
                    "submission": {
                        "generation": task.generation,
                        "owner_session_id": task.owner_session_id,
                        "updated_at": task.updated_at,
                        "result": task.result,
                        "result_ref": task.result_ref,
                        "completed_by": task.completed_by,
                        "completed_at": task.completed_at,
                    },
                }
            }
            conn.execute(
                "INSERT INTO task_steer (task_id, ts, fields, sender, idempotency_key)"
                " VALUES (?, ?, ?, 'evaluator', ?)",
                (task_id, ts, json.dumps(fields, separators=(",", ":")), key),
            )
            conn.execute(
                "UPDATE tasks SET status = ?, owner = ?, updated_at = ?,"
                " lease_expires_at = ?, last_seen_at = ?, last_liveness = NULL,"
                " activity = NULL, activity_updated_at = ?, completed_at = NULL,"
                " result = NULL, result_ref = NULL, completed_by = NULL,"
                " awaiting_steer = 0, card_draft = NULL, resume_requested = 0,"
                " monitor_kind = NULL, monitor_not_before = NULL WHERE id = ?",
                (to, expected_completed_by, ts, ts + queue.lease_seconds, ts, ts, task_id),
            )
            queue._audit(
                conn, task_id, ts=ts, from_status=task.status, to_status=to,
                worker="evaluator", note=f"submission rejected: {decision.reason}",
            )
            recovered = queue._fetch(conn, task_id)
            assert recovered is not None
            rejection_msg = (
                f"Task {task_id}'s completion claim was rejected: {decision.reason}\n"
                "Read the task and take its verification_rejection steer for the "
                "inspected submission and structured feedback. Continue the same goal "
                "in this session; suspend for intermediate waits, and submit only "
                "when the whole goal is satisfied."
            )
            if (
                enqueue_core_v2_inbox_and_wake(
                    conn,
                    task_id,
                    body=rejection_msg,
                    kind="rejection",
                    sender="evaluator",
                    ts=ts,
                    wake_suspended=False,
                )
                is not None
            ):
                task_cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(tasks)")
                }
                v2_updates: list[str] = []
                v2_params: list[object] = []
                if "lease_until" in task_cols:
                    v2_updates.append("lease_until = ?")
                    v2_params.append(ts + queue.lease_seconds)
                if "round_started_at" in task_cols:
                    v2_updates.append("round_started_at = ?")
                    v2_params.append(ts)
                if "claimed_at" in task_cols:
                    v2_updates.append("claimed_at = NULL")
                if "resume_started_at" in task_cols:
                    v2_updates.append("resume_started_at = NULL")
                if "pickup_confirmed_at" in task_cols:
                    v2_updates.append("pickup_confirmed_at = NULL")
                if v2_updates:
                    v2_params.append(task_id)
                    conn.execute(
                        f"UPDATE tasks SET {', '.join(v2_updates)} WHERE id = ?",  # noqa: S608
                        v2_params,
                    )
            else:
                queue._enqueue_wake(
                    conn, recovered, ts=ts,
                    message=rejection_msg,
                )
            recovered = queue._fetch(conn, task_id)
            assert recovered is not None
            conn.execute("COMMIT")
        queue._notify_wake()
        queue._notify_owned_transition()
        return CompletionOutcome(recovered, "task.rejected")
