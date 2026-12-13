"""``TaskQueue`` mixin: card/steer, wake-outbox, and pin-portability methods.

Extracted from :mod:`agent_dispatch.queue` as the next coherent responsibility
band after the earlier schedule / routing / spawn / producer-fence splits:
operator interaction state (cards, steer drafts/answers, wake delivery, and the
small pin-portability ``detach`` helper) is distinct from task creation,
claiming, and lifecycle transitions.

This mixin is composed into :class:`agent_dispatch.queue.TaskQueue` via
multiple inheritance; it relies on queue-owned primitives such as
``self._connect()``, ``self._fetch()``, ``self._audit()``, ``self._now()``,
``self._enqueue_wake()``'s transaction context, and the wake/owned-transition
notifiers. It is not usable standalone.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict
import json
import sqlite3
from typing import TYPE_CHECKING, Any, cast
import uuid

from .queue_common import (
    DEFAULT_WAKE_DELIVERY_LEASE_SECONDS,
    CompletionOutcome,
    Task,
    WakeOperation,
    _check_expected_status,
)
from .queue_records import SpawnState, Status, TaskError
from .queue_execution_handoff import require_execution_admission
from .queue_execution_wakes import wake_custody_clear_sql
from .registrations import RegistrationKind, RegistrationRecord, RegistrationStatus
from .steering import SteeringError, steer_request_fingerprint

if TYPE_CHECKING:
    from .queue import TaskQueue


class QueueSteeringMixin:
    """Card/steer, wake-outbox, and detach helpers for :class:`TaskQueue`."""

    if TYPE_CHECKING:
        lease_seconds: int
        _connect: Callable[[], sqlite3.Connection]
        _now: Callable[[float | None], float]
        _fetch: Callable[[sqlite3.Connection, str], Task | None]
        _audit: Callable[..., None]
        _enqueue_wake: Callable[..., WakeOperation]
        _notify_wake: Callable[[], None]
        _notify_owned_transition: Callable[[], None]
        list_registrations: Callable[..., list[RegistrationRecord]]

    @staticmethod
    def _has_headless_reservation(conn: sqlite3.Connection, task_id: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM spawn_reservations"
            " WHERE task_id = ? AND state IN (?, ?) AND"
            " (session_handle LIKE 'local-body:%' OR"
            " session_handle LIKE 'fleet-body:%')"
            " ORDER BY attempt DESC LIMIT 1",
            (task_id, SpawnState.SPAWNED, SpawnState.COLD),
        ).fetchone()
        return row is not None

    @staticmethod
    def _has_cold_headless_reservation(conn: sqlite3.Connection, task_id: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM spawn_reservations"
            " WHERE task_id = ? AND state = ? AND"
            " (session_handle LIKE 'local-body:%' OR"
            " session_handle LIKE 'fleet-body:%')"
            " LIMIT 1",
            (task_id, SpawnState.COLD),
        ).fetchone()
        return row is not None

    def _steering_disallowed_labels(self) -> set[str]:
        """Union of ``steering_disallowed_labels`` from every active
        registration -- the coordinator-side denylist a ``card
        set --request-input`` is checked against (see :meth:`set_card`).

        Deliberately **not** scoped to the task's ``target_machine``: an
        unpinned task is claimable on any machine
        (``queue_common.machine_matches``), and a worker on a machine other
        than the one a registration happens to be scoped to could otherwise
        claim that same label's unpinned task and bypass the denylist
        entirely (confirmed in PR review). The label itself is the policy
        unit -- there is no facility case where the same label should be
        blocked on one machine and allowed on another -- so this is a
        flat, facility-wide union regardless of ``reg.machine``. Only the
        two kinds that carry a ``labels``/``steering_disallowed_labels``
        pair (mirroring :data:`Supervisor.idle_nudge_exempt_labels`'s
        scope) are consulted.
        """
        blocked: set[str] = set()
        for kind in (*sorted(RegistrationKind.LANES), RegistrationKind.EVALUATOR):
            for reg in self.list_registrations(kind=kind, include_paused=False):
                if reg.status != RegistrationStatus.ACTIVE:
                    continue
                labels = reg.spec.get("steering_disallowed_labels")
                if labels:
                    blocked.update(labels)
        return blocked

    def set_card(
        self,
        task_id: str,
        worker_id: str,
        *,
        card: dict[str, Any],
        now: float | None = None,
    ) -> Task:
        """Attach a **card** to a held task the worker owns.

        A ``request_input`` card (the capability that suspends the task in
        ``awaiting_steer`` until a human answers) is refused with a
        :class:`TaskError` when the task carries a label any active
        registration has declared via ``steering_disallowed_labels`` --
        e.g. an evaluator-owned recipe (Intelligence Dampener's reviewer),
        a batch log writer, or an Adjudication Board worker, none of which
        have a human to hand a card to. The **default is permissive**: a
        task is free to post a steering card unless a registration
        explicitly names one of its labels (see the downstream tracker and
        copilot-extensions#3731 for the confirmed live incident this closes).
        A card with no ``request_input`` (a plain status note) is never
        gated -- it does not block the task's own resume path.
        """
        ts = self._now(now)
        card = {**card, "ts": ts, "revision": uuid.uuid4().hex}
        payload = json.dumps(card, separators=(",", ":"))
        awaiting = 1 if card.get("request_input") else 0
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = self._fetch(conn, task_id)
            if task is None:
                conn.execute("COMMIT")
                raise TaskError(f"no such task {task_id!r}")
            if task.status not in Status.HELD:
                conn.execute("COMMIT")
                raise TaskError(f"cannot set a card on a {task.status!r} task")
            if task.owner != worker_id:
                conn.execute("COMMIT")
                raise TaskError(f"task {task_id!r} owned by {task.owner!r}, not {worker_id!r}")
            if awaiting:
                blocked = self._steering_disallowed_labels()
                stray = blocked & set(task.labels)
                if stray:
                    conn.execute("COMMIT")
                    raise TaskError(
                        f"task {task_id!r} carries label(s) {sorted(stray)}, which a "
                        "registration's 'steering_disallowed_labels' forbids from "
                        "posting a request-input steering card -- this task type "
                        "owns its own resume path and has no human to hand a card to"
                    )
                from .queue_pool_recovery import pause_recovery
                pause_recovery(conn, task_id)
            to_status = Status.SUSPENDED if awaiting else task.status
            lease_expires_at = None if awaiting else ts + self.lease_seconds
            conn.execute(
                "UPDATE tasks SET card = ?, awaiting_steer = ?, status = ?,"
                " lease_expires_at = ?, last_liveness = NULL,"
                " activity = NULL, activity_updated_at = ?,"
                " last_seen_at = ?, updated_at = ? WHERE id = ?",
                (
                    payload,
                    awaiting,
                    to_status,
                    lease_expires_at,
                    ts,
                    ts,
                    ts,
                    task_id,
                ),
            )
            note = "card posted (awaiting steer)" if awaiting else "card posted"
            self._audit(
                conn,
                task_id,
                ts=ts,
                from_status=task.status,
                to_status=to_status,
                worker=worker_id,
                note=note,
            )
            result = self._fetch(conn, task_id)
            conn.execute("COMMIT")
        return result  # type: ignore[return-value]

    def submit_emitter_steer_outcome(
        self, task_id: str, **kwargs: Any,
    ) -> CompletionOutcome:
        """Delegate atomic guarded emitter update-steering with event outcome."""
        from .queue_emitter_steer import submit_emitter_steer as _submit

        return _submit(cast("TaskQueue", self), task_id, **kwargs)

    def submit_emitter_steer(
        self, task_id: str, **kwargs: Any,
    ) -> Task:
        """Delegate atomic guarded emitter update-steering to :mod:`queue_emitter_steer`."""
        return self.submit_emitter_steer_outcome(task_id, **kwargs).task

    def submit_steer(
        self,
        task_id: str,
        *,
        fields: dict[str, Any],
        sender: str | None = None,
        wake_requested: bool = False,
        wake_message: str | None = None,
        expected_status: str | None = None,
        expected_revision: str | None = None,
        idempotency_key: str | None = None,
        now: float | None = None,
    ) -> Task:
        """Submit an operator's answer (a **steer**) to a task's card.

        ``idempotency_key`` makes a retry of this exact submission safe: the
        coordinator's own write here is a single fast local transaction, but
        the *full HTTP round trip* can still exceed a client's request
        timeout under load (confirmed live: a client-reported failure whose
        task nonetheless showed the answer already recorded) -- without a
        key, blindly retrying on that ambiguous timeout would append a
        second, duplicate answer. With one, a retry carrying the same key
        is recognized here and returns the current task, re-running none of
        the status transition or wake-enqueue
        side effects a second time. Reusing the key with a different request
        refuses. A supplied card/owner revision is checked inside that same
        transaction, after exact-request replay and before any mutation.
        """
        ts = self._now(now)
        try:
            fingerprint = steer_request_fingerprint(
                fields=fields, sender=sender, wake_requested=wake_requested,
                wake_message=wake_message, expected_status=expected_status,
                expected_revision=expected_revision,
            )
        except SteeringError as exc:
            raise TaskError(str(exc)) from exc
        payload = json.dumps(fields, separators=(",", ":"))
        wake_enqueued = False
        notify_owned_transition = False
        # Normalize an empty-string key to "no key" -- the partial unique
        # index is on ``idempotency_key IS NOT NULL``, so a blank string is
        # still indexed; without this, the truthiness check below would
        # silently skip the dedup lookup for a blank key while the INSERT
        # still collided with it on retry, raising a raw SQLite uniqueness
        # error instead of returning the committed result.
        idempotency_key = idempotency_key or None
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if idempotency_key is not None:
                duplicate = conn.execute(
                    "SELECT request_fingerprint FROM task_steer"
                    " WHERE task_id = ? AND idempotency_key = ?",
                    (task_id, idempotency_key),
                ).fetchone()
                if duplicate is not None:
                    if duplicate["request_fingerprint"] != fingerprint:
                        raise TaskError(
                            "steering request key conflicts with a different or unverifiable legacy request"
                        )
                    task = self._fetch(conn, task_id)
                    conn.execute("COMMIT")
                    if task is None:
                        raise TaskError(f"no such task {task_id!r}")
                    return task
            task = self._fetch(conn, task_id)
            if task is None:
                conn.execute("COMMIT")
                raise TaskError(f"no such task {task_id!r}")
            try:
                _check_expected_status(task, expected_status)
                if expected_revision is not None and expected_revision != task.steering_revision:
                    raise TaskError("task card or owner changed; refresh and retry")
            except TaskError:
                conn.execute("COMMIT")
                raise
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
            if task.status == Status.SUSPENDED or (
                wake_requested and task.owner and task.owner_session_id is not None
            ):
                # Resuming the assigned body is how it reads and performs the closeout.
                require_execution_admission(conn, task_id, closeout_start=True)
            inserted = conn.execute(
                "INSERT INTO task_steer"
                " (task_id, ts, fields, sender, idempotency_key, request_fingerprint)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, ts, payload, sender, idempotency_key, fingerprint),
            )
            resumed = task.status == Status.SUSPENDED
            held = task.hold_reason is not None
            from .queue_pool_recovery import recovery_assignment, request_recovery
            from .core_v2.bridge_sync import (
                enqueue_core_v2_inbox_and_wake,
                format_steer_inbox_body,
                is_core_v2_managed_task,
            )
            pool_recovery = resumed and recovery_assignment(conn, task_id) is not None
            cold_headless = bool(resumed and self._has_headless_reservation(conn, task_id))
            core_v2_managed = (
                not held
                and not pool_recovery
                and not cold_headless
                and is_core_v2_managed_task(conn, task_id)
            )
            core_v2_inbox_id: int | None = None
            notify_owned_transition = resumed and not held
            if pool_recovery:
                conn.execute(
                    "UPDATE tasks SET awaiting_steer=0, card_draft=NULL WHERE id=?", (task_id,),
                )
                if not held:
                    request_recovery(
                        cast("TaskQueue", self), conn, cast(Task, self._fetch(conn, task_id)), ts=ts,
                        wake_requested=wake_requested, message=wake_message,
                    )
                    wake_enqueued = wake_requested
            elif held:
                conn.execute(
                    "UPDATE tasks SET awaiting_steer = 0, card_draft = NULL,"
                    " updated_at = ? WHERE id = ?",
                    (ts, task_id),
                )
            elif core_v2_managed:
                if resumed or wake_requested:
                    core_v2_inbox_id = enqueue_core_v2_inbox_and_wake(
                        conn,
                        task_id,
                        body=format_steer_inbox_body(fields, message=wake_message),
                        kind="steer",
                        sender=sender,
                        ts=ts,
                        wake_suspended=True,
                    )
                else:
                    conn.execute(
                        "UPDATE tasks SET awaiting_steer = 0, card_draft = NULL,"
                        " updated_at = ? WHERE id = ?",
                        (ts, task_id),
                    )
            elif cold_headless:
                conn.execute(
                    "UPDATE tasks SET awaiting_steer = 0, resume_requested = 1,"
                    " card_draft = NULL, updated_at = ?"
                    " WHERE id = ? AND status = ?",
                    (ts, task_id, Status.SUSPENDED),
                )
            elif resumed:
                conn.execute(
                    "UPDATE tasks SET status = ?, awaiting_steer = 0,"
                    " resume_requested = 0, lease_expires_at = ?,"
                    " last_seen_at = ?, last_liveness = NULL,"
                    " card_draft = NULL,"
                    " updated_at = ? WHERE id = ? AND status = ?",
                    (
                        Status.STARTED,
                        ts + self.lease_seconds,
                        ts,
                        ts,
                        task_id,
                        Status.SUSPENDED,
                    ),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET awaiting_steer = 0, card_draft = NULL,"
                    " updated_at = ? WHERE id = ?",
                    (ts, task_id),
                )
            self._audit(
                conn,
                task_id,
                ts=ts,
                from_status=task.status,
                to_status=(
                    Status.QUEUED
                    if core_v2_managed and resumed
                    else Status.STARTED
                    if resumed and not held and not cold_headless and not pool_recovery and not core_v2_managed
                    else task.status
                ),
                worker=sender,
                note=(
                    f"steer submitted{f' by {sender}' if sender else ''}"
                    f"{'; recovery held' if pool_recovery and held else ''}"
                    f"{'; recovery requested' if pool_recovery and not held else ''}"
                    f"{'; held' if held and not pool_recovery else ''}"
                    f"{'; core_v2 inbox enqueued' if core_v2_managed else ''}"
                    f"{'; resume requested for cold body' if cold_headless and not held else ''}"
                    f"{'; resumed' if resumed and not held and not cold_headless and not pool_recovery and not core_v2_managed else ''}"
                ),
            )
            result = self._fetch(conn, task_id)
            wake = None
            if (
                pool_recovery and wake_requested and result is not None
                and result.wake_operation_id is not None
            ):
                row = conn.execute(
                    "SELECT * FROM wake_outbox WHERE id=?", (result.wake_operation_id,),
                ).fetchone()
                wake = WakeOperation._from_row(row) if row is not None else None
            if (
                wake_requested
                and not held
                and not cold_headless and not pool_recovery and not core_v2_managed
                and result is not None
                and result.owner
                and result.owner_session_id is not None
            ):
                wake = self._enqueue_wake(
                    conn,
                    result,
                    message=wake_message,
                    ts=ts,
                )
                wake_enqueued = True
                result = self._fetch(conn, task_id)
            if result is None:
                raise TaskError(f"no such task {task_id!r}")
            wake_status = (
                "not_requested" if not wake_requested
                else "held" if held
                else "pending" if core_v2_inbox_id is not None
                else "resume_requested" if cold_headless or pool_recovery
                else wake.status if wake is not None
                else "no_owner" if result is not None and not result.owner
                else "no_owner_session"
            )
            acceptance: dict[str, Any] = {
                "request_id": idempotency_key, "request_fingerprint": fingerprint,
                "steer_id": inserted.lastrowid, "task_id": task_id, "accepted_at": ts,
                "status": result.status, "owner": result.owner,
                "owner_session_id": result.owner_session_id, "generation": result.generation,
                "steering_revision": task.steering_revision, "wake_status": wake_status,
                "wake_operation_id": wake.id if wake is not None else None,
            }
            if core_v2_inbox_id is not None:
                acceptance["core_v2_inbox_id"] = core_v2_inbox_id
            conn.execute(
                "UPDATE task_steer SET acceptance = ?, wake_operation_id = ? WHERE id = ?",
                (json.dumps(acceptance, separators=(",", ":")),
                 wake.id if wake is not None else None, inserted.lastrowid),
            )
            conn.execute("COMMIT")
        if wake_enqueued:
            self._notify_wake()
        if notify_owned_transition:
            self._notify_owned_transition()
        return result

    def steer_receipt(self, task_id: str, request_id: str) -> dict[str, Any] | None:
        """Original acceptance plus current consumption/original-wake observation."""
        v2_status: str | None = None
        with self._connect() as conn:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT acceptance, taken_at, wake_operation_id FROM task_steer"
                " WHERE task_id = ? AND idempotency_key = ?", (task_id, request_id),
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                return None
            if row["acceptance"] is None:
                raise TaskError("steering request has no verifiable acceptance receipt")
            acceptance = json.loads(row["acceptance"])
            wake_row = (
                conn.execute(
                    "SELECT * FROM wake_outbox WHERE task_id = ? AND id = ?",
                    (task_id, row["wake_operation_id"]),
                ).fetchone()
                if row["wake_operation_id"] is not None else None
            )
            raw_v2_inbox_id = acceptance.get("core_v2_inbox_id")
            if row["wake_operation_id"] is None and isinstance(raw_v2_inbox_id, int):
                from .core_v2.bridge_sync import read_core_v2_inbox_wake_status

                v2_status, _v2_consumed = read_core_v2_inbox_wake_status(
                    conn, task_id, raw_v2_inbox_id
                )
            conn.execute("COMMIT")
        if row["wake_operation_id"] is not None and wake_row is None:
            raise TaskError("steering request's original wake receipt is unavailable")
        wake = WakeOperation._from_row(wake_row) if wake_row is not None else None
        return {
            "acceptance": acceptance,
            "consumed_at": row["taken_at"],
            "wake": asdict(wake) if wake is not None else None,
            "wake_status": (
                wake.status
                if wake is not None
                else v2_status
                if v2_status is not None
                else acceptance["wake_status"]
            ),
        }

    def save_card_draft(
        self,
        task_id: str,
        *,
        fields: dict[str, Any],
        expected_revision: str | None = None,
        expected_draft_revision: str | None = None,
        now: float | None = None,
    ) -> Task:
        """Persist an operator's **not-yet-submitted** draft answer."""
        ts = self._now(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = self._fetch(conn, task_id)
            if task is None:
                conn.execute("COMMIT")
                raise TaskError(f"no such task {task_id!r}")
            self._check_draft_basis(task, expected_revision, expected_draft_revision)
            if task.status in Status.CONCLUDED:
                conn.execute("COMMIT")
                raise TaskError(f"cannot save a draft on a {task.status!r} task")
            draft = {"fields": fields, "ts": ts, "revision": uuid.uuid4().hex}
            if expected_revision is not None:
                draft["steering_revision"] = expected_revision
            payload = json.dumps(draft, separators=(",", ":"))
            conn.execute(
                "UPDATE tasks SET card_draft = ?, updated_at = ? WHERE id = ?",
                (payload, ts, task_id),
            )
            result = self._fetch(conn, task_id)
            conn.execute("COMMIT")
        return result  # type: ignore[return-value]

    @staticmethod
    def _check_draft_basis(
        task: Task, expected_revision: str | None, expected_draft_revision: str | None,
    ) -> None:
        if expected_revision is None and expected_draft_revision is None:
            return
        if not expected_revision or not expected_draft_revision:
            raise TaskError("both expected card and draft revisions are required")
        if task.steering_revision != expected_revision:
            raise TaskError("task card or owner changed; refresh before changing its draft")
        if task.card_draft_revision != expected_draft_revision:
            raise TaskError("task draft changed; refresh before changing its draft")

    def clear_card_draft(
        self, task_id: str, *, expected_revision: str | None = None,
        expected_draft_revision: str | None = None, now: float | None = None,
    ) -> Task:
        """Clear a task's saved draft."""
        ts = self._now(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = self._fetch(conn, task_id)
            if task is None:
                conn.execute("COMMIT")
                raise TaskError(f"no such task {task_id!r}")
            self._check_draft_basis(task, expected_revision, expected_draft_revision)
            conn.execute(
                "UPDATE tasks SET card_draft = NULL, updated_at = ? WHERE id = ?",
                (ts, task_id),
            )
            result = self._fetch(conn, task_id)
            conn.execute("COMMIT")
        return result  # type: ignore[return-value]

    def take_steer(
        self,
        task_id: str,
        worker_id: str,
        *,
        all_pending: bool = False,
        now: float | None = None,
    ) -> dict[str, Any] | list[dict[str, Any]] | None:
        """Consume held-work steering or the original owner's closeout instruction."""
        ts = self._now(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = self._fetch(conn, task_id)
            if task is None:
                conn.execute("COMMIT")
                raise TaskError(f"no such task {task_id!r}")
            from .queue_relevance import closeout_request
            from .queue_relevance_delivery import closeout_owner_matches
            closeout = closeout_request(conn, task_id)
            if closeout is not None and (
                not closeout_owner_matches(task, closeout) or task.hold_reason is not None
            ):
                raise TaskError("closeout steering requires its original unheld owner and generation")
            if closeout is None and task.status not in Status.HELD:
                conn.execute("COMMIT")
                raise TaskError(f"cannot take a steer on a {task.status!r} task")
            owner = closeout["owner"] if closeout is not None else task.owner
            if owner != worker_id:
                conn.execute("COMMIT")
                raise TaskError(f"task {task_id!r} owned by {owner!r}, not {worker_id!r}")
            rows = conn.execute(
                "SELECT id, ts, fields, sender FROM task_steer "
                "WHERE task_id = ? AND taken = 0"
                + (" AND id = ?" if closeout is not None else "") + " ORDER BY id ASC"
                + ("" if all_pending else " LIMIT 1"),
                (task_id, closeout["steer_id"]) if closeout is not None else (task_id,),
            ).fetchall()
            if not rows:
                if task.status in Status.HELD:
                    conn.execute(
                        "UPDATE tasks SET lease_expires_at = ?, last_seen_at = ?,"
                        " updated_at = ? WHERE id = ?",
                        (ts + self.lease_seconds, ts, ts, task_id),
                    )
                conn.execute("COMMIT")
                return [] if all_pending else None
            conn.executemany(
                "UPDATE task_steer SET taken = 1, taken_at = ? WHERE id = ?",
                [(ts, row["id"]) for row in rows],
            )
            conn.execute(
                "UPDATE tasks SET lease_expires_at = CASE WHEN status IN ('claimed','started')"
                " THEN ? ELSE lease_expires_at END, last_seen_at = ?,"
                " updated_at = ? WHERE id = ?",
                (ts + self.lease_seconds, ts, ts, task_id),
            )
            self._audit(
                conn,
                task_id,
                ts=ts,
                from_status=task.status,
                to_status=task.status,
                worker=worker_id,
                note=(f"{len(rows)} steers taken" if all_pending else "steer taken"),
            )
            conn.execute("COMMIT")
        result = [
            {
                "id": row["id"],
                "ts": row["ts"],
                "fields": json.loads(row["fields"] or "{}"),
                "sender": row["sender"],
            }
            for row in rows
        ]
        return result if all_pending else result[0]

    def steer_log(self, task_id: str) -> list[dict[str, Any]]:
        """The full steer inbox for a task (oldest first), excluding receipt-only rows."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, ts, fields, sender, taken, taken_at FROM task_steer "
                "WHERE task_id = ? AND COALESCE(json_extract(acceptance, '$.receipt_only'), 0) = 0 "
                "ORDER BY id ASC",
                (task_id,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "ts": r["ts"],
                "fields": json.loads(r["fields"] or "{}"),
                "sender": r["sender"],
                "taken": bool(r["taken"]),
                "taken_at": r["taken_at"],
            }
            for r in rows
        ]

    def list_wakes(self, task_id: str) -> list[WakeOperation]:
        """List a task's durable wake operations, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM wake_outbox WHERE task_id = ? ORDER BY wake_seq ASC",
                (task_id,),
            ).fetchall()
        return [WakeOperation._from_row(row) for row in rows]

    def _wake_is_current(self, task: Task | None, wake: WakeOperation, *,
                         conn: sqlite3.Connection | None = None) -> bool:
        if conn is None:
            with self._connect() as conn:
                return self._wake_is_current(task, wake, conn=conn)
        from .queue_relevance import closeout_request
        from .queue_relevance_delivery import closeout_wake
        if closeout_request(conn, wake.task_id) is not None:
            return task is not None and closeout_wake(conn, wake)
        return bool(
            task is not None
            and (
                task.status == Status.STARTED and wake.pool_recovery_revision is None
                or task.status == Status.SUSPENDED and task.resume_requested
                and wake.pool_recovery_revision is not None
            )
            and task.owner == wake.owner
            and wake.owner_session_id is not None
            and task.owner_session_id == wake.owner_session_id
            and task.generation == wake.generation
            and task.wake_operation_id == wake.id
        )

    def recover_inflight_wakes(
        self,
        *,
        now: float | None = None,
        lease_seconds: float = DEFAULT_WAKE_DELIVERY_LEASE_SECONDS,
    ) -> int:
        """Return only expired ``delivering`` rows to pending."""
        ts = self._now(now)
        with self._connect() as conn:
            if conn.execute(
                "SELECT 1 FROM wake_outbox WHERE status = 'delivering'"
                " AND COALESCE(execution_send_state, '') NOT IN ('pending', 'unknown')"
                " AND COALESCE(delivery_expires_at, updated_at + ?) <= ? LIMIT 1",
                (max(0.01, lease_seconds), ts),
            ).fetchone() is None:
                return 0
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                "SELECT * FROM wake_outbox WHERE status = 'delivering'"
                " AND COALESCE(execution_send_state, '') NOT IN ('pending', 'unknown')"
                " AND COALESCE(delivery_expires_at, updated_at + ?) <= ?",
                (max(0.01, lease_seconds), ts),
            ).fetchall()
            for row in rows:
                wake = WakeOperation._from_row(row)
                if wake.pool_recovery_revision is not None:
                    accepted = row["execution_send_state"] == "sent"
                    conn.execute(
                        "UPDATE wake_outbox SET status=?, delivery_token=NULL,"
                        " delivery_expires_at=NULL, last_error=?,"
                        " delivered_at=CASE WHEN ? THEN COALESCE(delivered_at, ?) ELSE delivered_at END,"
                        " updated_at=? WHERE id=?",
                        ("delivered" if accepted else "failed",
                         None if accepted else "recovery interrupted before send admission",
                         accepted, ts, ts, wake.id),
                    )
                    conn.execute(
                        "UPDATE tasks SET wake_status=? WHERE id=? AND wake_operation_id=?",
                        ("delivered" if accepted else "failed", wake.task_id, wake.id),
                    )
                    continue
                conn.execute(
                    "UPDATE wake_outbox SET status = 'pending',"
                    " delivery_token = NULL, delivery_expires_at = NULL,"
                    " not_before = ?, updated_at = ?"
                    " WHERE id = ? AND status = 'delivering'"
                    " AND COALESCE(delivery_expires_at, updated_at + ?) <= ?",
                    (ts, ts, wake.id, max(0.01, lease_seconds), ts),
                )
                conn.execute(
                    "UPDATE tasks SET wake_status = 'pending'"
                    " WHERE id = ? AND wake_operation_id = ?",
                    (wake.task_id, wake.id),
                )
                task = self._fetch(conn, wake.task_id)
                if task is not None:
                    self._audit(
                        conn,
                        wake.task_id,
                        ts=ts,
                        from_status=task.status,
                        to_status=task.status,
                        worker=wake.owner,
                        note=f"wake recovered ({wake.id})",
                    )
            conn.execute("COMMIT")
        return len(rows)

    def claim_due_wake(
        self,
        *,
        now: float | None = None,
        lease_seconds: float = DEFAULT_WAKE_DELIVERY_LEASE_SECONDS,
    ) -> WakeOperation | None:
        """Atomically claim the oldest due current wake operation."""
        ts = self._now(now)
        with self._connect() as conn:
            if conn.execute(
                "SELECT 1 FROM wake_outbox WHERE status = 'pending' AND not_before <= ? LIMIT 1",
                (ts,),
            ).fetchone() is None:
                return None
            conn.execute("BEGIN IMMEDIATE")
            while True:
                row = conn.execute(
                    "SELECT * FROM wake_outbox"
                    " WHERE status = 'pending' AND not_before <= ?"
                    " AND (pool_recovery_revision IS NULL OR NOT EXISTS ("
                    " SELECT 1 FROM tasks held WHERE held.id=wake_outbox.task_id"
                    " AND (held.hold_reason IS NOT NULL OR held.awaiting_steer=1)))"
                    " AND NOT EXISTS (SELECT 1 FROM task_relevance_closeouts c"
                    " JOIN tasks held ON held.id=c.task_id"
                    " WHERE c.task_id=wake_outbox.task_id AND held.hold_reason IS NOT NULL)"
                    " AND (execution_send_state = 'sent' OR ("
                    + wake_custody_clear_sql("wake_outbox") +
                    " AND NOT EXISTS (SELECT 1 FROM execution_admission_closures c"
                    " JOIN tasks t ON t.repo = c.repo AND t.source = c.source"
                    " WHERE t.id = wake_outbox.task_id)))"
                    " ORDER BY created_at ASC, id ASC LIMIT 1",
                    (ts,),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                wake = WakeOperation._from_row(row)
                task = self._fetch(conn, wake.task_id)
                if not self._wake_is_current(task, wake, conn=conn):
                    conn.execute(
                        "UPDATE wake_outbox SET status = 'stale', updated_at = ?,"
                        " last_error = 'task fence advanced' WHERE id = ?"
                        " AND status = 'pending'",
                        (ts, wake.id),
                    )
                    conn.execute(
                        "UPDATE tasks SET wake_status = 'stale'"
                        " WHERE id = ? AND wake_operation_id = ?",
                        (wake.task_id, wake.id),
                    )
                    if task is not None:
                        self._audit(
                            conn,
                            wake.task_id,
                            ts=ts,
                            from_status=task.status,
                            to_status=task.status,
                            worker=wake.owner,
                            note=f"wake stale ({wake.id})",
                        )
                    continue
                token = uuid.uuid4().hex
                cur = conn.execute(
                    "UPDATE wake_outbox SET status = 'delivering',"
                    " attempts = attempts + 1, delivery_token = ?,"
                    " delivery_expires_at = ?, updated_at = ?"
                    " WHERE id = ? AND status = 'pending'",
                    (token, ts + max(0.01, lease_seconds), ts, wake.id),
                )
                if not cur.rowcount:
                    continue
                conn.execute(
                    "UPDATE tasks SET wake_status = 'delivering'"
                    " WHERE id = ? AND wake_operation_id = ?",
                    (wake.task_id, wake.id),
                )
                claimed = conn.execute(
                    "SELECT * FROM wake_outbox WHERE id = ?", (wake.id,)
                ).fetchone()
                conn.execute("COMMIT")
                return WakeOperation._from_row(claimed)

    def finish_wake(
        self,
        operation_id: str,
        delivery_token: str,
        *,
        delivered: bool,
        error: str | None = None,
        max_attempts: int = 8,
        retry_base: float = 1.0,
        now: float | None = None,
    ) -> WakeOperation:
        """Record delivery or retry a claimed wake with exponential backoff."""
        ts = self._now(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM wake_outbox WHERE id = ?", (operation_id,)
            ).fetchone()
            if row is None:
                conn.execute("COMMIT")
                raise TaskError(f"no such wake operation {operation_id!r}")
            wake = WakeOperation._from_row(row)
            if wake.status != "delivering" or wake.delivery_token != delivery_token:
                conn.execute("COMMIT")
                raise TaskError(f"wake operation {operation_id!r} is not held by this delivery")
            if row["execution_send_state"] in {"pending", "unknown"}:
                conn.execute("COMMIT")
                return wake
            if row["execution_send_state"] == "sent":
                delivered = True
            task = self._fetch(conn, wake.task_id)
            from .queue_pool_recovery import recovery_wake
            managed_recovery = task is not None and recovery_wake(conn, task, wake.id)
            if not self._wake_is_current(task, wake, conn=conn):
                status = "stale"
                note = f"wake stale ({wake.id})"
                params = (status, ts, "task fence advanced", wake.id)
                conn.execute(
                    "UPDATE wake_outbox SET status = ?, updated_at = ?,"
                    " delivery_token = NULL, delivery_expires_at = NULL,"
                    " last_error = ? WHERE id = ?",
                    params,
                )
            elif delivered:
                status = "delivered"
                note = f"wake delivered ({wake.id})"
                conn.execute(
                    "UPDATE wake_outbox SET status = 'delivered', updated_at = ?,"
                    " delivered_at = COALESCE(delivered_at, ?), delivery_token = NULL,"
                    " delivery_expires_at = NULL, last_error = NULL"
                    " WHERE id = ?",
                    (ts, ts, wake.id),
                )
            elif managed_recovery or wake.attempts >= max(1, max_attempts):
                status = "failed"
                note = f"wake failed ({wake.id})"
                conn.execute(
                    "UPDATE wake_outbox SET status = 'failed', updated_at = ?,"
                    " delivery_token = NULL, delivery_expires_at = NULL,"
                    " last_error = ? WHERE id = ?",
                    (ts, error or "delivery failed", wake.id),
                )
            else:
                status = "pending"
                delay = min(
                    60.0,
                    max(0.01, retry_base) * float(2 ** max(0, wake.attempts - 1)),
                )
                note = f"wake retry scheduled ({wake.id})"
                conn.execute(
                    "UPDATE wake_outbox SET status = 'pending', updated_at = ?,"
                    " not_before = ?, delivery_token = NULL,"
                    " delivery_expires_at = NULL, last_error = ?"
                    " WHERE id = ?",
                    (ts, ts + delay, error or "delivery failed", wake.id),
                )
            conn.execute(
                "UPDATE tasks SET wake_status = ? WHERE id = ? AND wake_operation_id = ?",
                (status, wake.task_id, wake.id),
            )
            if task is not None:
                self._audit(
                    conn,
                    wake.task_id,
                    ts=ts,
                    from_status=task.status,
                    to_status=task.status,
                    worker=wake.owner,
                    note=note,
                )
            result = conn.execute("SELECT * FROM wake_outbox WHERE id = ?", (wake.id,)).fetchone()
            conn.execute("COMMIT")
        return WakeOperation._from_row(result)

    def wake_metrics(self, *, now: float | None = None) -> dict[str, int | float | None]:
        """Return durable outbox counts and oldest pending age."""
        ts = self._now(now)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS count FROM wake_outbox GROUP BY status"
            ).fetchall()
            oldest = conn.execute(
                "SELECT MIN(created_at) FROM wake_outbox WHERE status IN ('pending', 'delivering')"
            ).fetchone()[0]
        counts = {
            "pending": 0,
            "delivering": 0,
            "delivered": 0,
            "failed": 0,
            "stale": 0,
        }
        counts.update({row["status"]: row["count"] for row in rows})
        return {
            **counts,
            "oldest_pending_age": (round(ts - oldest, 3) if oldest is not None else None),
        }

    def detach(self, task_id: str, *, now: float | None = None) -> Task:
        """Demote a hard worktree pin to a soft affinity (portability)."""
        ts = self._now(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            task = self._fetch(conn, task_id)
            if task is None:
                conn.execute("COMMIT")
                raise TaskError(f"no such task {task_id!r}")
            requires = [r for r in task.requires if not r.startswith("worktree:")]
            affinity = dict(task.affinity)
            if task.target_worktree:
                affinity["worktree"] = task.target_worktree
            conn.execute(
                "UPDATE tasks SET requires = ?, affinity = ?, target_worktree = NULL,"
                " updated_at = ? WHERE id = ?",
                (json.dumps(requires), json.dumps(affinity), ts, task_id),
            )
            result = self._fetch(conn, task_id)
            conn.execute("COMMIT")
        return result  # type: ignore[return-value]
