"""``TaskQueue`` mixin: suspend/resume and the cooldown monitor reconciler.

Extracted from :mod:`agent_dispatch.queue_lifecycle` (module-size discipline
-- see ``AGENTS.md``'s note on new additions going into a sibling mixin
rather than a near-ceiling module) as its own coherent responsibility band:
parking a task dormant, waking it back up, and -- Phase 3 of
``efforts/active/agent-dispatch-monitor-and-confirmed-state/README.md`` --
the periodic pass that auto-resumes a suspended task whose default
**cooldown monitor** (see :mod:`agent_dispatch.monitors`) has elapsed.

This mixin is composed into :class:`agent_dispatch.queue.TaskQueue` via
multiple inheritance; it relies on queue-owned primitives such as
``self._connect()``, ``self._fetch()``, ``self._audit()``, ``self._now()``,
``self._transition()``, and ``self._notify_owned_transition()`` (all defined
by sibling mixins) and is not usable standalone.

**Why a bare cooldown-due resume can reuse :meth:`resume` unchanged:**
``resume()`` already branches, inside ``_transition``'s
``reembody_headless_on_wake`` handling, between an interactive owner (a live
``owner_session_id`` -- transitions straight to ``started`` and optionally
enqueues a wake nudge) and a cold-headless owner (no live session -- stays
``suspended`` but flips ``resume_requested`` for the supervisor's own
``release_resumed_cold_tasks`` poll to pick up). The reconciler below never
needs to re-derive that split itself; it just calls ``resume()`` on the
task's own current owner once the monitor is due.
"""

from __future__ import annotations

import math
import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .queue import TaskQueue
    from .queue_common import RunWaiterWakeOperation

from .monitors import DEFAULT_SUSPEND_COOLDOWN_SECONDS, MonitorKind, suspend_monitor_columns
from .queue_common import (
    PROGRESS_SUMMARY_MAX,
    Task,
    _TASK_BULK_SELECT,
    _check_expected_status,
    _clip,
    _task_transition_spec,
)
from .queue_records import Status, TaskError
from .queue_lifecycle_host import single_task
from .pr_observation_store import observation_store_path
from .reviewer_loops import (
    active_reviewer_loop_lifecycle_configs,
    reviewer_loop_deadline,
    reviewer_loop_lifecycle_for_task,
    reviewer_loop_runtime_scope,
)

log = logging.getLogger("agent-dispatch.queue-suspend")


class QueueSuspendMixin:
    """Suspend, resume, and cooldown-monitor reconciliation for :class:`TaskQueue`."""

    if TYPE_CHECKING:
        db_path: str
        lease_seconds: int
        _now: Callable[[float | None], float]
        _connect: Callable[[], AbstractContextManager[sqlite3.Connection]]
        _fetch: Callable[[sqlite3.Connection, str], Task | None]
        _audit: Callable[..., None]
        _transition: Callable[..., Task | tuple[Task, bool]]
        _notify_wake: Callable[[], None]
        _notify_owned_transition: Callable[[], None]
        supersede_run_waiter_with_wake: Callable[..., Any]

        def read_payload(self, task_or_id: Task | str) -> str | None: ...
        def list_run_waiter_wakes(self, task_id: str) -> list[RunWaiterWakeOperation]: ...

    def suspend(
        self,
        task_id: str,
        worker_id: str,
        *,
        reason: str,
        expected_status: str | None = None,
        expected_generation: int | None = None,
        expected_owner_session_id: str | None = None,
        reject_pending_steer: bool = True,
        cooldown_seconds: float | None = DEFAULT_SUSPEND_COOLDOWN_SECONDS,
        now: float | None = None,
    ) -> Task:
        """Park a ``started`` task as dormant while preserving its owner.

        Per the vision's *suspension-requires-a-monitor* behavior, a bare
        suspend (``cooldown_seconds`` left at its default) always gets a
        real, bounded, checkable monitor -- never an unwatched idle. Pass
        ``cooldown_seconds=None`` only when the caller has arranged its own,
        more specific wait (e.g. an operator steer answer already pending).
        """
        meaningful = _clip(reason, PROGRESS_SUMMARY_MAX)
        if meaningful is None:
            raise TaskError("suspend requires a non-empty reason")
        ts = self._now(now)
        monitor_columns = suspend_monitor_columns(now=ts, cooldown_seconds=cooldown_seconds)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._fetch(conn, task_id)
            if current is None:
                conn.execute("COMMIT")
                raise TaskError(f"no such task {task_id!r}")
            if expected_generation is not None and (
                current.generation != expected_generation
                or current.owner_session_id != expected_owner_session_id
            ):
                raise TaskError(f"task {task_id!r} ownership incarnation changed")
            try:
                _check_expected_status(current, expected_status)
            except TaskError:
                conn.execute("COMMIT")
                raise
            if current.status == Status.SUSPENDED and current.owner == worker_id:
                if current.monitor_kind == MonitorKind.UPDATE.value:
                    conn.execute("COMMIT")
                    raise TaskError(
                        f"task {task_id!r} is suspended for an active update refresh; "
                        "ordinary suspend cannot overwrite the update monitor"
                    )
                from .queue_pool_recovery import pause_recovery
                pause_recovery(conn, task_id)
                conn.execute(
                    "UPDATE tasks SET monitor_kind = ?, monitor_not_before = ?,"
                    " updated_at = ? WHERE id = ?",
                    (
                        monitor_columns["monitor_kind"],
                        monitor_columns["monitor_not_before"],
                        ts,
                        task_id,
                    ),
                )
                self._audit(
                    conn,
                    task_id,
                    ts=ts,
                    from_status=Status.SUSPENDED,
                    to_status=Status.SUSPENDED,
                    worker=worker_id,
                    note=f"suspend: {meaningful}",
                )
                result = self._fetch(conn, task_id)
                conn.execute("COMMIT")
                assert result is not None
                return result
            conn.execute("COMMIT")
        allowed, to = _task_transition_spec("suspend")
        return single_task(self._transition(
            task_id,
            allowed=allowed,
            to=to,
            worker_id=worker_id,
            now=ts,
            note=f"suspend: {meaningful}",
            extra={"lease_expires_at": None, "last_liveness": None, **monitor_columns},
            expected_generation=expected_generation,
            expected_owner_session_id=expected_owner_session_id,
            reject_pending_steer=reject_pending_steer,
        ))

    def resume(
        self,
        task_id: str,
        worker_id: str,
        *,
        wake_requested: bool = False,
        wake_message: str | None = None,
        adopt_owner_session_id: str | None = None,
        reuse_session: bool = False,
        expected_owner_session_id: str | None = None,
        expected_generation: int | None = None,
        now: float | None = None,
    ) -> Task:
        """Request pool recovery, or resume a legacy non-pool owner."""
        ts = self._now(now)
        from .core_v2.bridge_sync import (
            enqueue_core_v2_inbox_and_wake,
            is_core_v2_managed_task,
        )
        from .queue_execution_handoff import require_execution_admission
        from .queue_pool_recovery import recovery_assignment, request_recovery
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current = self._fetch(conn, task_id)
            if current is not None and recovery_assignment(conn, task_id) is not None:
                if current.owner != worker_id or (
                    expected_generation is not None and (
                        current.generation != expected_generation
                        or current.owner_session_id != expected_owner_session_id
                    )
                ) or adopt_owner_session_id not in (None, current.owner_session_id):
                    raise TaskError("pool recovery cannot replace its owner or native incarnation")
                result = request_recovery(
                    cast("TaskQueue", self), conn, current, ts=ts, wake_requested=wake_requested,
                    message=wake_message,
                )
                conn.commit()
                self._notify_wake()
                self._notify_owned_transition()
                assert result is not None
                return result
            if (
                current is not None
                and current.status == Status.SUSPENDED
                and adopt_owner_session_id is None
                and is_core_v2_managed_task(conn, task_id)
            ):
                if current.owner not in (None, worker_id):
                    raise TaskError(
                        f"task {task_id!r} owned by {current.owner!r}, not {worker_id!r}"
                    )
                if expected_generation is not None and current.generation != expected_generation:
                    raise TaskError(
                        f"task {task_id!r} generation changed "
                        f"(expected {expected_generation}, got {current.generation})"
                    )
                if (
                    (expected_generation is not None or expected_owner_session_id is not None)
                    and current.owner_session_id != expected_owner_session_id
                ):
                    raise TaskError(
                        f"task {task_id!r} owner_session_id changed "
                        f"(expected {expected_owner_session_id!r}, got {current.owner_session_id!r})"
                    )
                if current.hold_reason is not None:
                    raise TaskError(f"task {task_id!r} is held: {current.hold_reason}")
                require_execution_admission(conn, task_id)
                v2_inbox_id = enqueue_core_v2_inbox_and_wake(
                    conn,
                    task_id,
                    body=wake_message or f"Task {task_id} resumed.",
                    kind="resume",
                    sender=worker_id,
                    ts=ts,
                    wake_suspended=True,
                )
                if v2_inbox_id is not None:
                    resumed_v2 = self._fetch(conn, task_id)
                    assert resumed_v2 is not None
                    self._audit(
                        conn,
                        task_id,
                        ts=ts,
                        from_status=Status.SUSPENDED,
                        to_status=resumed_v2.status,
                        worker=worker_id,
                        note="resume",
                    )
                    conn.commit()
                    self._notify_owned_transition()
                    return resumed_v2
            conn.commit()
        extra: dict[str, object] = {
            "lease_expires_at": ts + self.lease_seconds,
            "last_seen_at": ts,
            "last_liveness": None,
            "resume_requested": 0,
            "monitor_kind": None,
            "monitor_not_before": None,
        }
        if adopt_owner_session_id is not None:
            extra["owner_session_id"] = adopt_owner_session_id
        from .acquisition_receipts import start_authority
        authority = (
            start_authority(cast("TaskQueue", self), task_id)
            if adopt_owner_session_id is not None
            else None
        )
        allowed, to = _task_transition_spec("resume")
        resumed = single_task(self._transition(
            task_id,
            allowed=allowed,
            to=to,
            worker_id=worker_id,
            now=ts,
            note="resume",
            extra=extra,
            bump_generation=adopt_owner_session_id is not None,
            expected_owner_session_id=expected_owner_session_id,
            expected_generation=expected_generation,
            reembody_headless_on_wake=not reuse_session,
            wake_requested=wake_requested,
            wake_message=wake_message,
            reject_if_held=True,
            idempotent_replay=adopt_owner_session_id is None,
            start_acquisition_authority=authority,
        ))
        self._notify_owned_transition()
        return resumed

    def reconcile_cooldowns(self, *, now: float | None = None) -> int:
        """Auto-resume every ``suspended`` task whose cooldown has elapsed.

        A companion reconciliation pass to the liveness GC / orphan reap /
        handoff-fallback loops (see :mod:`agent_dispatch.coordinator_loops`):
        this is what makes a bare suspend a genuine round-robin time-slice
        rather than a wait nothing ever revisits. Reuses :meth:`resume`
        unchanged for both an interactive and a cold-headless owner -- see
        this module's docstring. A task that raced with a manual
        resume/steer/abandon in between is simply skipped this pass.
        """
        ts = self._now(now)
        with self._connect() as conn:
            has_v2_col = any(
                str(r["name"]) == "core_v2_managed"
                for r in conn.execute("PRAGMA table_info(tasks)")
            )
            select_cols = "id, owner, core_v2_managed" if has_v2_col else "id, owner"
            rows = conn.execute(
                f"SELECT {select_cols} FROM tasks WHERE status = ? AND monitor_kind = ?"  # noqa: S608
                " AND monitor_not_before IS NOT NULL AND monitor_not_before <= ?"
                " AND resume_requested=0",
                (Status.SUSPENDED, MonitorKind.COOLDOWN.value, ts),
            ).fetchall()
        resumed = 0
        for row in rows:
            task_id, owner = row["id"], row["owner"]
            is_v2 = has_v2_col and bool(row["core_v2_managed"])
            if not owner and not is_v2:
                continue
            effective_worker = owner or "cooldown-reconciler"
            try:
                self.resume(
                    task_id,
                    effective_worker,
                    wake_requested=True,
                    wake_message=(
                        f"Task {task_id}'s cooldown elapsed while it was "
                        "suspended. Re-read it and resume from the recorded "
                        "state."
                    ),
                    now=ts,
                )
            except TaskError:
                continue
            resumed += 1
        return resumed

    def reconcile_reviewer_deadlines(self, *, now: float | None = None) -> int:
        """Wake suspended reviewer tasks once their stale deadline elapses."""
        ts = self._now(now)
        current_machine, current_env = reviewer_loop_runtime_scope()
        registrations = active_reviewer_loop_lifecycle_configs(
            self,
            current_machine=current_machine,
            current_env=current_env,
        )
        if not registrations:
            return 0
        resumed = 0
        for task in self._iter_suspended_reviewer_candidates():
            try:
                if (
                    not task.owner
                    or not task.evaluator_ref
                    or task.resume_requested
                    or task.wake_status in {"pending", "delivering"}
                ):
                    continue
                config = reviewer_loop_lifecycle_for_task(
                    registrations,
                    repo=task.repo,
                    evaluator_ref=task.evaluator_ref,
                )
                if config is None or config.stale_after_days is None:
                    continue
                deadline = reviewer_loop_deadline(
                    {
                        "task": {
                            "payload_inline": self.read_payload(task),
                            "payload_ref": task.payload_ref,
                        }
                    },
                    stale_after_days=config.stale_after_days,
                    observation_store_path=observation_store_path(self.db_path),
                )
                if deadline is None or not math.isfinite(deadline) or deadline > ts:
                    continue
                wakes = [
                    wake
                    for wake in self.list_run_waiter_wakes(task.id)
                    if wake.status in {"pending", "delivering"}
                ]
                if wakes:
                    continue
                message = (
                    f"Task {task.id}'s reviewer stale deadline elapsed while it was "
                    "suspended. Re-check the change and resolve it instead of leaving "
                    "the review parked."
                )
                result = self.supersede_run_waiter_with_wake(
                    task.id,
                    reason="reviewer stale deadline elapsed",
                    message=message,
                    sender="agent-dispatch-reviewer-loop",
                    now=ts,
                )
                if result is None:
                    self.resume(
                        task.id,
                        task.owner,
                        wake_requested=True,
                        wake_message=message,
                        now=ts,
                    )
            except TaskError:
                continue
            except Exception:
                log.warning(
                    "reviewer stale reconcile skipped task %s after data/read failure",
                    task.id,
                    exc_info=True,
                )
                continue
            resumed += 1
        return resumed

    def _iter_suspended_reviewer_candidates(
        self, *, batch_size: int = 500
    ) -> Iterator[Task]:
        cursor: tuple[float, str] | None = None
        with self._connect() as conn:
            while True:
                params: list[object] = [Status.SUSPENDED, batch_size]
                cursor_clause = ""
                if cursor is not None:
                    params = [Status.SUSPENDED, cursor[0], cursor[0], cursor[1], batch_size]
                    cursor_clause = (
                        " AND (created_at < ? OR (created_at = ? AND id < ?))"
                    )
                rows = conn.execute(
                    f"SELECT {_TASK_BULK_SELECT} FROM tasks"
                    " WHERE status = ? AND require_verification = 1"
                    " AND evaluator_ref IS NOT NULL"
                    f"{cursor_clause}"
                    " ORDER BY created_at DESC, id DESC LIMIT ?",
                    params,
                ).fetchall()
                if not rows:
                    break
                for row in rows:
                    yield Task._from_row(row)
                tail = rows[-1]
                cursor = (float(tail["created_at"]), str(tail["id"]))
                if len(rows) < batch_size:
                    break
