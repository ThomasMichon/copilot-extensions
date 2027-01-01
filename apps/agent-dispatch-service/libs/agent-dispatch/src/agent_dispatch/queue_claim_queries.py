"""``TaskQueue`` mixin: claim, inbox, list/search, and reservation lookups.

Extracted from :mod:`agent_dispatch.queue` as the final queue core slice after
storage/creation and lifecycle/wake extraction: this band is the read/query
surface plus the claim-time selection logic that consumes the stored task rows.

This mixin is composed into :class:`agent_dispatch.queue.TaskQueue` via
multiple inheritance; it relies on the storage mixin for
``self._canonical_repo()``, ``self._canonical_selector_tokens()``,
``self._fetch()``, and ``self._audit()`` and is not usable standalone.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import sqlite3
from collections.abc import Iterable, Sequence
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Any, cast

from .queue_common import (
    ClaimOutcome,
    Task,
    _CLAIM_REJECTION_EVENT_LIMIT,
    _MAX_AFFINITY,
    _TASK_BULK_SELECT,
    machine_matches,
    worker_id_for,
)
from .queue_records import SpawnReservation, Status, TaskError
from .queue_dedup import find_live_dedup_task
from .queue_execution_handoff import closed_execution, require_execution_admission
from .assignment_workspace import AssignmentWorkspace

if TYPE_CHECKING:
    from .assignment_workspace import RelationshipWriter
    from .queue import TaskQueue


class QueueClaimQueriesMixin:
    """Claim, inbox, query, and reservation lookup methods for ``TaskQueue``."""

    if TYPE_CHECKING:
        lease_seconds: int
        eval_lease_seconds: int
        SWEEP_STATES: tuple[str, ...]
        _relationship_writer: RelationshipWriter | None

        def _connect(self) -> AbstractContextManager[sqlite3.Connection]: ...
        def _canonical_repo(self, repo: str | None) -> str | None: ...
        def _canonical_selector_tokens(
            self, values: Iterable[str], *, strict: bool = False,
        ) -> builtins.list[str]: ...
        def _now(self, now: float | None) -> float: ...
        def _fetch(self, conn: sqlite3.Connection, task_id: str) -> Task | None: ...
        def _audit(self, conn: sqlite3.Connection, task_id: str, **kwargs: Any) -> None: ...
        def require_worker_admission(self) -> None: ...
        def _replay_relationship_claim(self, *args: Any, **kwargs: Any) -> Any: ...
        def _retain_task_relationship(self, *args: Any, **kwargs: Any) -> Any: ...
        def _claim_fence_rejection(self, *args: Any, **kwargs: Any) -> Any: ...
        def _record_claim_rejection(self, *args: Any, **kwargs: Any) -> Any: ...
        def _notify_owned_transition(self, *args: Any, **kwargs: Any) -> None: ...
        def _acknowledge_relationship_claim(self, *args: Any, **kwargs: Any) -> Task | None: ...

    def claim_one(
        self,
        worker_id: str,
        capabilities: Iterable[str] = (),
        *,
        repo: str | None = None,
        machine: str | None = None,
        worktree: str | None = None,
        task_id: str | None = None,
        now: float | None = None,
        lease_seconds: int | None = None,
        evaluation: bool = False,
        _with_outcome: bool = False,
        assignment_workspace: AssignmentWorkspace | None = None,
    ) -> Task | ClaimOutcome | None:
        """Atomically lease the best eligible ``queued`` task, or ``None``."""
        self.require_worker_admission()
        replay = self._replay_relationship_claim(task_id, worker_id, assignment_workspace)
        if replay is not None:
            return ClaimOutcome(task=replay, producer_rejections=[]) if _with_outcome else replay
        repo = self._canonical_repo(repo)
        ts = self._now(now)
        caps = set(self._canonical_selector_tokens(capabilities))
        full_caps = set(caps)
        if machine:
            full_caps.add(f"machine:{machine}")
        if worktree:
            full_caps.add(f"worktree:{worktree}")
        if repo:
            full_caps.add(f"repo:{repo}")
        if lease_seconds is not None:
            lease = lease_seconds
        elif evaluation:
            lease = self.eval_lease_seconds
        else:
            lease = self.lease_seconds
        from .ci_repair_spawn import authority_snapshot, claim_admissions
        ci_admissions = claim_admissions(cast("TaskQueue", self), worker_id, full_caps, repo, task_id)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if task_id is not None:
                rows = conn.execute(
                    f"SELECT {_TASK_BULK_SELECT}, producer_request_hash FROM tasks "
                    "WHERE id = ? AND status = ? AND not_before <= ? AND hold_reason IS NULL"
                    " AND NOT EXISTS (SELECT 1 FROM task_relevance_closeouts r WHERE r.task_id=tasks.id)",
                    (task_id, Status.QUEUED, ts),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_TASK_BULK_SELECT}, producer_request_hash FROM tasks "
                    "WHERE status = ? AND not_before <= ? AND hold_reason IS NULL"
                    " AND NOT EXISTS (SELECT 1 FROM task_relevance_closeouts r WHERE r.task_id=tasks.id)"
                    " ORDER BY created_at ASC",
                    (Status.QUEUED, ts),
                ).fetchall()
            chosen: sqlite3.Row | None = None
            best_affinity = -1
            producer_rejections: list[dict[str, object]] = []
            for row in rows:
                if row["kind"] == "standing-charter":
                    if task_id is not None:
                        raise TaskError("standing charter requires explicit attachment admission")
                    continue
                if repo is not None and row["repo"] != repo:
                    continue
                if task_id is None:
                    from .queue_task_relationships import latest_relationship

                    previous = latest_relationship(conn, row["id"])
                    if previous is not None and (
                        self._relationship_writer is None
                        or assignment_workspace is None
                        or json.loads(previous["task_relationship"])["state"] not in {"closed", "absent"}
                    ):
                        continue
                from .queue_pool_placement import pool_assignment
                if pool_assignment(conn, row["id"], include_released=True) is not None:
                    if task_id is not None:
                        raise TaskError("retained pool assignment requires allocator placement")
                    continue
                if closed_execution(conn, row["id"]) is not None:
                    if task_id is not None:
                        require_execution_admission(conn, row["id"])
                    continue
                from .core_v2.bridge_sync import has_retained_core_v2_resources
                if has_retained_core_v2_resources(conn, row["id"]):
                    if task_id is not None:
                        raise TaskError(
                            "task retains an active core_v2 session or pending cleanup and "
                            "cannot be claimed by a legacy worker"
                        )
                    continue
                if row["source"] == "ci-repair":
                    task = self._fetch(conn, row["id"])
                    if task is None or ci_admissions.get(task.id) != authority_snapshot(conn, task):
                        continue
                rejection = self._claim_fence_rejection(conn, row)
                if rejection is not None:
                    if "_fingerprint" not in rejection:
                        rejection["_fingerprint"] = hashlib.sha256(
                            json.dumps(
                                {
                                    "task_id": row["id"],
                                    "repo": row["repo"],
                                    "source": row["source"],
                                    "labels": row["labels"],
                                    "producer_fence": row["producer_fence"],
                                    "producer_request_hash": row["producer_request_hash"],
                                    "reason": rejection["reason"],
                                },
                                ensure_ascii=True,
                                separators=(",", ":"),
                                sort_keys=True,
                            ).encode("utf-8")
                        ).hexdigest()
                        rejection["fingerprint"] = str(rejection["_fingerprint"])[:16]
                    if len(
                        producer_rejections
                    ) < _CLAIM_REJECTION_EVENT_LIMIT and self._record_claim_rejection(
                        conn, rejection, ts=ts
                    ):
                        rejection.pop("_fingerprint")
                        producer_rejections.append(rejection)
                    continue
                requires = set(
                    self._canonical_selector_tokens(
                        json.loads(row["requires"] or "[]"), strict=False
                    )
                )
                if not requires.issubset(full_caps):
                    continue
                excludes = set(
                    self._canonical_selector_tokens(
                        json.loads(row["excludes"] or "[]"), strict=False
                    )
                )
                if excludes & full_caps:
                    continue
                if not machine_matches(row["target_machine"], machine):
                    continue
                if row["target_worktree"] is not None and row["target_worktree"] != worktree:
                    continue
                score = self._affinity_score(json.loads(row["affinity"] or "{}"), worker_id, caps)
                if score > best_affinity:
                    best_affinity, chosen = score, row
                    if score == _MAX_AFFINITY:
                        break
            if chosen is None:
                conn.execute("COMMIT")
                outcome = ClaimOutcome(
                    task=None,
                    producer_rejections=producer_rejections,
                )
                return outcome if _with_outcome else None
            self.require_worker_admission()
            relationship_event = None
            if self._relationship_writer is not None and assignment_workspace is None:
                raise TaskError("qualified assignment requires its original workspace identity")
            if assignment_workspace is not None:
                relationship_event = self._retain_task_relationship(
                    conn, self._fetch(conn, chosen["id"]), assignment_workspace,
                    worker_id=worker_id, generation=chosen["generation"] + 1, ts=ts,
                )
            else:
                from .queue_task_relationships import latest_relationship
                if latest_relationship(conn, chosen["id"]) is not None:
                    raise TaskError("governed task assignment requires its original workspace contract")
            conn.execute(
                "UPDATE tasks SET status = ?, owner = ?, claimed_at = ?, updated_at = ?,"
                " lease_expires_at = ?, last_seen_at = ?, generation = generation + 1,"
                " owner_session_id = NULL, last_liveness = NULL, activity = NULL,"
                " attempts = attempts + 1 WHERE id = ? AND status = ?",
                (Status.CLAIMED, worker_id, ts, ts, ts + lease, ts, chosen["id"], Status.QUEUED),
            )
            if any(
                str(r["name"]) == "core_v2_managed"
                for r in conn.execute("PRAGMA table_info(tasks)")
            ):
                conn.execute(
                    "UPDATE tasks SET core_v2_managed = 0 WHERE id = ?",
                    (chosen["id"],),
                )
            if relationship_event is None:
                self._audit(
                    conn,
                    chosen["id"],
                    ts=ts,
                    from_status=Status.QUEUED,
                    to_status=Status.CLAIMED,
                    worker=worker_id,
                    note="claim",
                )
            task = self._fetch(conn, chosen["id"])
            conn.execute("COMMIT")
        if task is not None:
            self._notify_owned_transition()
        if relationship_event is not None and task is not None:
            task = self._acknowledge_relationship_claim(
                task.id, worker_id, task.generation, event_id=relationship_event,
            )
        outcome = ClaimOutcome(
            task=task,
            producer_rejections=producer_rejections,
        )
        return outcome if _with_outcome else task

    def claim_outcome(self, *args: object, **kwargs: object) -> ClaimOutcome:
        """Claim a task and return newly recorded producer rejection events."""
        kwargs["_with_outcome"] = True
        result = self.claim_one(*args, **kwargs)  # type: ignore[arg-type]
        assert isinstance(result, ClaimOutcome)
        return result

    def mine(
        self, machine: str, worktree: str, *, repo: str | None = None
    ) -> dict[str, list[Task]]:
        """Return an agent's inbox: tasks ``assigned`` to it and ``owned`` by it."""
        repo = self._canonical_repo(repo)
        owner = worker_id_for(machine, worktree)
        repo_clause = " AND repo = ?" if repo is not None else ""
        repo_param: tuple[str, ...] = (repo,) if repo is not None else ()
        with self._connect() as conn:
            assigned_rows = conn.execute(
                f"SELECT {_TASK_BULK_SELECT} FROM tasks WHERE status = ? AND ("  # noqa: S608
                "  target_worktree = ?"
                "  OR (target_machine = ? COLLATE NOCASE AND target_worktree IS NULL)"
                ")" + repo_clause + " ORDER BY created_at ASC",
                (Status.QUEUED, worktree, machine, *repo_param),
            ).fetchall()
            owned_rows = conn.execute(
                f"SELECT {_TASK_BULK_SELECT} FROM tasks "
                "WHERE owner = ? AND status IN (?, ?, ?)"
                + repo_clause
                + " ORDER BY created_at ASC",
                (
                    owner,
                    Status.CLAIMED,
                    Status.STARTED,
                    Status.SUSPENDED,
                    *repo_param,
                ),
            ).fetchall()
        return {
            "assigned": [Task._from_row(r) for r in assigned_rows],
            "owned": [Task._from_row(r) for r in owned_rows],
        }

    @staticmethod
    def _affinity_score(affinity: dict[str, str], worker_id: str, caps: set[str]) -> int:
        """Rank a queued task for a worker: exact agent match > capability hint > any."""
        if not affinity:
            return 0
        pref_agent = affinity.get("agent")
        if pref_agent in (worker_id, "same") and pref_agent is not None:
            return _MAX_AFFINITY
        pref_cap = affinity.get("capability")
        if pref_cap is not None and pref_cap in caps:
            return 1
        return 0

    def get(self, task_id: str) -> Task | None:
        with self._connect() as conn:
            return self._fetch(conn, task_id)

    def has_pending_wakes(self) -> bool:
        """Return whether a pending wake exists, including a delayed retry."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM wake_outbox WHERE status = 'pending' LIMIT 1"
            ).fetchone()
        return row is not None

    def list(
        self,
        *,
        repo: str | None = None,
        status: str | Sequence[str] | None = None,
        target_machine: str | None = None,
        target_repo: str | None = None,
        label: str | None = None,
        evaluator_ref: str | None = None,
        require_verification: bool | None = None,
        source: str | None = None,
        origin_ref: str | None = None,
        exclusive_key: str | None = None,
        category: str | None = None,
        standing_parent_id: str | None = None,
        kind: str | None = None,
        limit: int = 200,
    ) -> list[Task]:
        """List tasks, optionally filtered. Newest first."""
        repo = self._canonical_repo(repo)
        clauses: list[str] = []
        params: list[object] = []
        if kind is not None:
            if kind not in ("finite", "standing-charter"):
                raise TaskError("task kind must be 'finite' or 'standing-charter'")
            clauses.append("kind = ?")
            params.append(kind)
        from .task_categories import category_value
        category = category_value(category, selection=True)
        if category is not None:
            clauses.append("category = ?")
            params.append(category)
        if standing_parent_id is not None:
            clauses.append("standing_parent_id = ?")
            params.append(standing_parent_id)
        if repo is not None:
            clauses.append("repo = ?")
            params.append(repo)
        if status is not None:
            statuses = [status] if isinstance(status, str) else list(status)
            if statuses:
                placeholders = ",".join("?" for _ in statuses)
                clauses.append(f"status IN ({placeholders})")
                params.extend(statuses)
        if target_machine is not None:
            clauses.append("target_machine = ? COLLATE NOCASE")
            params.append(target_machine)
        if target_repo is not None:
            clauses.append("target_repo = ?")
            params.append(target_repo)
        if evaluator_ref is not None:
            if evaluator_ref:
                clauses.append("evaluator_ref = ?")
                params.append(evaluator_ref)
            else:
                clauses.append("evaluator_ref IS NULL")
        if require_verification is not None:
            clauses.append("require_verification = ?")
            params.append(1 if require_verification else 0)
        if source is not None:
            clauses.append("source = ?")
            params.append(source)
        if origin_ref is not None:
            clauses.append("origin_ref = ?")
            params.append(origin_ref)
        if exclusive_key is not None:
            clauses.append("exclusive_key = ?")
            params.append(exclusive_key)
        if label is not None:
            clauses.append(
                "EXISTS (SELECT 1 FROM json_each("
                "CASE WHEN json_valid(tasks.labels) THEN tasks.labels ELSE '[]' END"
                ") "
                "WHERE json_each.value = ?)"
            )
            params.append(label)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_TASK_BULK_SELECT} FROM tasks {where} ORDER BY created_at DESC LIMIT ?",  # noqa: S608
                params,
            ).fetchall()
        return [Task._from_row(r) for r in rows]

    def lookup_dedup(self, dedup_key: str, *, repo: str | None) -> Task | None:
        """Read the exact repo/key's create-dedup occupant, without mutating it."""
        if not isinstance(repo, str) or not repo.strip():
            raise TaskError("dedup lookup requires a non-empty repo lane")
        if not isinstance(dedup_key, str) or not dedup_key.strip():
            raise TaskError("dedup lookup requires a non-empty dedup_key")
        canonical_repo = self._canonical_repo(repo)
        if canonical_repo is None:
            raise TaskError("dedup lookup requires a non-empty repo lane")
        with self._connect() as conn:
            return find_live_dedup_task(conn, canonical_repo, dedup_key)

    def find(self, text: str, *, repo: str | None = None, limit: int = 50,
             category: str | None = None) -> builtins.list[Task]:
        """Substring search over title/prompt."""
        repo = self._canonical_repo(repo)
        like = f"%{text}%"
        repo_clause = " AND repo = ?" if repo is not None else ""
        repo_param: tuple[str, ...] = (repo,) if repo is not None else ()
        from .task_categories import category_value
        category = category_value(category, selection=True)
        category_clause = " AND category = ?" if category else ""
        category_param: tuple[str, ...] = (category,) if category else ()
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_TASK_BULK_SELECT} FROM tasks "
                "WHERE (title LIKE ? OR prompt LIKE ?)"
                + repo_clause
                + category_clause
                + " ORDER BY created_at DESC LIMIT ?",
                (like, like, *repo_param, *category_param, limit),
            ).fetchall()
        return [Task._from_row(r) for r in rows]

    def sweep(self, *, repo: str | None = None, limit: int = 500,
              category: str | None = None) -> builtins.list[Task]:
        """Return the dedup corpus: every non-abandoned task, newest first."""
        return self.list(repo=repo, status=self.SWEEP_STATES, limit=limit, category=category)

    def events(self, task_id: str) -> builtins.list[dict[str, object]]:
        """Return the append-only audit trail for a task, oldest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, from_status, to_status, worker, note FROM task_events "
                "WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def progress_log(self, task_id: str) -> builtins.list[dict[str, object]]:
        """Return the accumulated append-only progress log for a task."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, phase, summary, detail, worker FROM task_progress "
                "WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_reservation(self, key: str) -> SpawnReservation | None:
        """Return one reservation by key, or ``None``."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM spawn_reservations WHERE key = ?", (key,)).fetchone()
        return SpawnReservation._from_row(row) if row else None

    def latest_reservation(self, task_id: str) -> SpawnReservation | None:
        """Return the highest-attempt reservation for a task, or ``None``."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM spawn_reservations WHERE task_id = ? ORDER BY attempt DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        return SpawnReservation._from_row(row) if row else None

    def list_reservations(
        self,
        *,
        task_id: str | None = None,
        state: str | Sequence[str] | None = None,
        repo: str | None = None,
        label: str | None = None,
        conclusion_state: str | None = None,
        native_release_pending: bool | None = None,
        pool_accountable: bool = False,
        pool_instance: tuple[str, str, str] | None = None,
        resume_requested: bool | None = None,
        task_status: str | Sequence[str] | None = None,
        latest_only: bool = False,
        before_reserved_at: float | None = None,
        before_key: str | None = None,
        limit: int = 200,
    ) -> builtins.list[SpawnReservation]:
        """List spawn reservations, newest first, optionally filtered.

        ``latest_only`` restricts the result to each task's single
        highest-``attempt`` reservation row (one row per ``task_id``). A
        task retried several times accumulates one reservation row per
        attempt, most now superseded; without this, a state filter (e.g.
        ``state="failed"``) orders and limits across EVERY historical row,
        so many tasks' old, already-superseded failed attempts can crowd
        out an older task's single current-and-still-failed reservation out
        of a bounded ``limit`` -- exactly the latest-only semantics
        :func:`agent_dispatch.doctor.find_stuck_queued_reservations` needs.

        ``task_status`` filters to the OWNING task's current status (e.g.
        ``"queued"``) -- distinct from ``latest_only``: even with
        duplicate attempts collapsed, a currently-``FAILED`` reservation
        whose task has already moved on (completed, abandoned, dead-
        lettered, or otherwise concluded) still consumes the bounded
        ``limit`` ahead of an actually-still-``queued`` task's own failed
        reservation. Filtering by task status at the query layer (via the
        same ``tasks`` join already used for ``repo``/``label``) keeps the
        limit's whole budget spent on tasks the caller actually cares
        about.
        """
        repo = self._canonical_repo(repo)
        if pool_accountable and limit == 0:
            return []
        clauses: list[str] = []
        params: list[object] = []
        if task_id is not None:
            clauses.append("r.task_id = ?")
            params.append(task_id)
        single_state = False
        if state is not None:
            states = [state] if isinstance(state, str) else list(state)
            single_state = len(states) == 1
            clauses.append(f"r.state IN ({','.join('?' * len(states))})")
            params.extend(states)
        if latest_only:
            clauses.append(
                "r.attempt = (SELECT MAX(r2.attempt) FROM spawn_reservations r2 "
                "WHERE r2.task_id = r.task_id)"
            )
        join_tasks = (
            repo is not None
            or label is not None
            or resume_requested is not None
            or task_status is not None
        )
        if repo is not None:
            clauses.append("t.repo = ?")
            params.append(repo)
        if label is not None:
            clauses.append("EXISTS (SELECT 1 FROM json_each(t.labels) WHERE value = ?)")
            params.append(label)
        if conclusion_state is not None:
            clauses.append("r.conclusion_state = ?")
            params.append(conclusion_state)
        if native_release_pending is not None:
            clauses.append("r.native_release_pending = ?")
            params.append(int(native_release_pending))
        drive_from_bindings = (
            pool_accountable
            and task_id is None
            and native_release_pending is not True
            and conclusion_state is None
            and not single_state
        )
        if pool_accountable and not drive_from_bindings:
            clauses.append(
                "EXISTS (SELECT 1 FROM pool_reservation_bindings p WHERE p.reservation_key = r.key)"
            )
        if pool_instance is not None:
            from .pool_instances import pool_instance_identity
            if len(pool_instance) != 3:
                raise TaskError("reservation query requires an exact pool instance")
            pool_instance_identity(dict(zip(("registration_id", "machine", "env"), pool_instance)))
            if drive_from_bindings:
                clauses.append("p.registration_id = ? AND p.machine = ? AND p.env = ?")
            else:
                clauses.append(
                    "(NOT EXISTS (SELECT 1 FROM pool_reservation_bindings p WHERE p.reservation_key = r.key) "
                    "OR EXISTS (SELECT 1 FROM pool_reservation_bindings p WHERE p.reservation_key = r.key "
                    "AND p.registration_id = ? AND p.machine = ? AND p.env = ?))"
                )
            params.extend(pool_instance)
        if resume_requested is not None:
            clauses.append("t.resume_requested = ?")
            params.append(1 if resume_requested else 0)
        if task_status is not None:
            statuses = [task_status] if isinstance(task_status, str) else list(task_status)
            clauses.append(f"t.status IN ({','.join('?' * len(statuses))})")
            params.extend(statuses)
        if before_reserved_at is not None:
            if before_key is not None:
                clauses.append("(r.reserved_at < ? OR (r.reserved_at = ? AND r.key < ?))")
                params.extend([before_reserved_at, before_reserved_at, before_key])
            else:
                clauses.append("r.reserved_at < ?")
                params.append(before_reserved_at)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        from_clause = (
            "FROM pool_reservation_bindings p CROSS JOIN spawn_reservations r ON r.key = p.reservation_key "
            if drive_from_bindings
            else "FROM spawn_reservations r "
        )
        with self._connect() as conn:
            if pool_accountable:
                # All classification reads must share the reservation snapshot.
                conn.execute("BEGIN")
            query = (
                f"SELECT r.* {from_clause}"
                f"{'JOIN tasks t ON t.id = r.task_id ' if join_tasks else ''}"
                f"{where} ORDER BY r.reserved_at DESC, r.key DESC"
            )
            if pool_accountable:
                from .queue_pool_accountability import ReservationAccountability
                accounting = ReservationAccountability(conn)
                rows = []
                for row in conn.execute(query, params):
                    if accounting.accountable(row):
                        rows.append(row)
                        if limit >= 0 and len(rows) >= limit:
                            break
            else:
                rows = conn.execute(query + " LIMIT ?", [*params, limit]).fetchall()
        return [SpawnReservation._from_row(r) for r in rows]
