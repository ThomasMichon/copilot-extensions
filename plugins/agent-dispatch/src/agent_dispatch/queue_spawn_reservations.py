"""``TaskQueue`` mixin: atomic spawn-reservation lifecycle (the
spawn-at-most-once safety model over ``spawn_reservations``).

Extracted from :mod:`agent_dispatch.queue` (Phase 10 componentization,
``efforts/active/review-automation-reliability`` #2423), covering
reservation acquisition (``reserve_spawn``) and the rearm/retire/defer/fail
active-state transitions. The conclusion-retry claim/revalidate family
(``record_spawn_conclusion``, ``claim_spawn_conclusion_retry``,
``validate_spawn_conclusion_claim``) later split further into its own
sibling mixin, :mod:`agent_dispatch.queue_spawn_conclusion` (module size);
``_validate_conclusion_claim``/``_newer_worktree_reservation`` stayed here
since ``_update_reservation`` (below, used by several transitions that
remain in this module) also needs them. The three simple
read-only lookups (``get_reservation``, ``latest_reservation``,
``list_reservations``) stayed behind in ``queue.py`` itself, both because
``list_reservations`` calls ``self._canonical_repo`` (a ``TaskQueue``
helper genuinely defined there) and to keep this module comfortably under
the 1,000-line cap.

``SpawnReservation``/``TaskError``/``SpawnState``/``Status`` live in the
dependency-free :mod:`agent_dispatch.queue_records`, imported here as
ordinary top-level names -- no circular import, and
``typing.get_type_hints()`` resolves cleanly on every method (applying the
``queue_schedule_registry.py`` review lesson from the start).

:class:`SpawnReservationMixin` is composed into
:class:`agent_dispatch.queue.TaskQueue`; it relies on ``self._connect()``
and ``self._now()`` from that class and is not usable standalone.
Deferral lives in :mod:`agent_dispatch.queue_spawn_deferral`, inherited
here so the historical ``SpawnReservationMixin.defer_spawn`` surface stays
available.
"""

from __future__ import annotations

import logging
import math
import hashlib
import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from .queue_allocation_revisions import revision_disposed
from .queue_records import ExclusiveKeyBusyError, SpawnReservation, SpawnState, Status, TaskError
from .queue_spawn_deferral import SpawnDeferralMixin
from .queue_spawn_completion import SpawnCompletionMixin
from .queue_spawn_release import SpawnReleaseMixin
from .queue_spawn_workspace import SpawnWorkspaceMixin
from .queue_pool_placement import PoolAssignment, PoolPlacement, pool_assignment
from .queue_pool_startup import PoolStartupMixin, advance_pool_startup
from .queue_spawn_cooling import validate_cooling_publication
from .task_execution import require_spawn_intent
from .queue_execution_custody import require_execution_send_reconciliation
from .queue_execution_wakes import require_no_wake_for_release
from . import queue_session_origin

log = logging.getLogger("agent-dispatch.queue")


def spawn_key(task_id: str, attempt: int) -> str:
    """The canonical reservation key for a (task, attempt) spawn."""
    return f"dispatch-task:{task_id}:{attempt}"
def _validate_conclusion_claim(
    stored_token: object,
    stored_expires_at: object,
    supplied_token: str | None,
    *,
    now: float,
    required: bool = False,
) -> None:
    if required and not stored_token:
        raise TaskError("cleanup claim token is required")
    if isinstance(stored_token, str) and stored_token:
        if supplied_token is None:
            raise TaskError("cleanup claim token is required")
        if supplied_token != stored_token:
            raise TaskError("cleanup claim changed")
        try:
            claim_expires_at = float(stored_expires_at) if isinstance(stored_expires_at, (str, float, int)) else 0.0
        except (TypeError, ValueError):
            claim_expires_at = 0.0
        if claim_expires_at <= now:
            raise TaskError("cleanup claim expired")
    elif supplied_token is not None:
        raise TaskError("cleanup claim changed")


def _newer_worktree_reservation(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    key: str,
) -> sqlite3.Row | None:
    if not row["worktree"]:
        return None
    newer: sqlite3.Row | None = conn.execute(
        "SELECT key FROM spawn_reservations "
        "WHERE key <> ? AND (worktree = ? OR inherited_worktree = ?) "
        "AND reserved_at >= ? ORDER BY reserved_at DESC LIMIT 1",
        (
            key,
            row["worktree"],
            row["worktree"],
            row["reserved_at"],
        ),
    ).fetchone()
    return newer


class SpawnReservationMixin(SpawnDeferralMixin, SpawnCompletionMixin, SpawnReleaseMixin, SpawnWorkspaceMixin, PoolStartupMixin):
    """Spawn-reservation lifecycle methods for :class:`TaskQueue`."""

    # -- spawn reservations --------------------------------------------------

    def reserve_spawn(
        self, task_id: str, *, reserved_by: str | None = None, now: float | None = None,
        allow_suspended_reembodiment: bool = False,
        driver: str | None = None, session_origin_transport: str | None = None,
        allocation_revision: int | None = None,
        pool_catalog_revision: int | None = None,
    ) -> tuple[SpawnReservation, bool]:
        """Reserve a spawn, preserving the historical two-value result."""
        reservation, reserved, _ = self._reserve_spawn(
            task_id, reserved_by=reserved_by, now=now,
            allow_suspended_reembodiment=allow_suspended_reembodiment,
            driver=driver, allocation_revision=allocation_revision,
            pool_catalog_revision=pool_catalog_revision, session_origin_transport=session_origin_transport,
        )
        return reservation, reserved

    def place_pool_task(
        self, task_id: str, *, reserved_by: str, catalog_revision: int, driver: str = "cli",
        startup_timeout: float = 600, expected_instance: tuple[str, str, str] | None = None, session_origin_transport: str | None = None,
    ) -> PoolPlacement:
        """Return the reservation and matching assignment captured under one lock."""
        reservation, reserved, assignment = self._reserve_spawn(
            task_id, reserved_by=reserved_by, driver=driver,
            pool_catalog_revision=catalog_revision, pool_startup_timeout=startup_timeout,
            expected_instance=expected_instance, session_origin_transport=session_origin_transport,
        )
        if assignment is None or assignment.reservation_key != reservation.key:
            raise TaskError("pool placement has no matching transactional assignment")
        return PoolPlacement(reservation, reserved, assignment)

    def _reserve_spawn(
        self, task_id: str, *, reserved_by: str | None = None, now: float | None = None,
        allow_suspended_reembodiment: bool = False, driver: str | None = None,
        allocation_revision: int | None = None, pool_catalog_revision: int | None = None,
        pool_startup_timeout: float = 600, session_origin_transport: str | None = None,
        expected_instance: tuple[str, str, str] | None = None,
    ) -> tuple[SpawnReservation, bool, PoolAssignment | None]:
        """Atomically reserve the right to spawn an embody worker for ``task_id``.

        This is the primitive that makes "queued task -> exactly one host embody
        session" durable and idempotent. It is **distinct from the execution
        claim**: the claim is taken later by the embodied worker under its own
        worktree identity; this reservation is taken by the *spawner* (a
        ``create --spawn`` CLI, or the supervisor loop) *before* launching
        embody, so a crash / re-poll / lease-expiry between observing a
        spawn-eligible task and actually spawning it can never double-spawn.

        Explicit placement binds the allocator claim and original allocation
        cohort here. Legacy, active/suspended and CI-repair admission is unchanged.

        Semantics (all under one write lock):

        * If an **active** reservation
          (``reserving``/``spawned``/``cold``/``releasing``) already exists for
          the task, return it with ``False`` -- the task is already being
          spawned or its prior allocation is still being released; the caller
          must **not** spawn.
        * Otherwise require a queued task's ``not_before <= now`` before
          minting a fresh reservation. Active replay and suspended
          re-embodiment do not admit new queued work.
          ``attempt`` is ``max(prior attempts) + 1`` (``1`` for the first), keyed
          ``dispatch-task:<task_id>:<attempt>``, in state ``reserving``. Return
          it with ``True`` -- the caller owns this spawn.

        A prior ``failed``/``settled`` reservation normally permits a retry
        with a fresh key, but unresolved send custody still requires transport
        reconciliation. Reservation state alone does not establish send absence.

        ``allow_suspended_reembodiment`` (PR #2913 review finding): the default
        eligibility gate requires ``queued`` and unowned -- the normal
        pool-spawn shape. A **suspended** task is never claimable (``claim``
        only ever picks from ``queued``) and always retains its owner from
        before suspension, so it can never satisfy that gate at all -- yet
        interactive re-embodiment (:mod:`agent_dispatch.interactive_embody`)
        legitimately needs to mint a reservation for exactly this case. Set
        ``True`` to additionally accept a ``suspended`` task regardless of
        owner; every other check (active-reservation dedupe, exclusive-key
        carry-forward) is unchanged.
        """
        from .queue import TaskQueue
        assert isinstance(self, TaskQueue)
        ts = self._now(now)
        from .queue_pool_placement import require_selected_instance, validate_pool_request
        validate_pool_request(
            pool_catalog_revision, reserved_by, allow_suspended_reembodiment,
            driver, pool_startup_timeout, expected_instance,
        )
        if allocation_revision is not None and (
            type(allocation_revision) is not int or not 1 <= allocation_revision <= 2**63 - 1
        ):
            raise TaskError("allocation revision must be a positive integer")
        from .ci_repair_spawn import authority_snapshot, reservation_authorized
        admission = None
        with self._connect() as probe:
            candidate = self._fetch(probe, task_id)
            if candidate and candidate.source == "ci-repair":
                admission = authority_snapshot(probe, candidate)
                if not reservation_authorized(probe, candidate, reserved_by):
                    raise TaskError("CI repair reservation requires independently verified authority")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if pool_catalog_revision is not None:
                ts = self._now(now)
                if not math.isfinite(ts):
                    raise TaskError("pool placement requires a finite admission time")
            task = self._fetch(conn, task_id)
            if task is None:
                conn.execute("COMMIT")
                raise TaskError(f"no such task {task_id!r}")
            if pool_catalog_revision is not None and task.source == "ci-repair":
                raise TaskError("CI repair placement requires its independently admitted coordinator lane")
            require_spawn_intent(conn, task)
            if task.source == "ci-repair":
                if admission != authority_snapshot(conn, task):
                    raise TaskError("CI repair reservation requires its registered admission lane")
            rows = conn.execute(
                "SELECT * FROM spawn_reservations WHERE task_id = ? ORDER BY attempt ASC",
                (task_id,),
            ).fetchall()
            assigned_pool = pool_assignment(conn, task_id)
            if assigned_pool is not None and pool_catalog_revision is None:
                raise TaskError("retained pool assignment requires the pool placement operation")
            if pool_catalog_revision is not None:
                if any(row["state"] in SpawnState.ACTIVE for row in rows):
                    current = next(row for row in rows if row["state"] in SpawnState.ACTIVE)
                    if assigned_pool is None or assigned_pool.reservation_key != current["key"]:
                        if conn.execute(
                            "SELECT 1 FROM pool_worker_decline_closeouts WHERE reservation_key=?",
                            (current["key"],),
                        ).fetchone():
                            raise TaskError("declined reservation is still accountable; native retirement pending")
                        raise TaskError("legacy reservation cannot be adopted as a pool claim")
                    require_selected_instance(expected_instance, assigned_pool)
                    if allocation_revision is not None and allocation_revision != current["allocation_revision"]:
                        raise TaskError("active reservation conflicts with requested allocation revision")
                    return queue_session_origin.reservation_record(current, session_origin_transport), False, assigned_pool
            identity = conn.execute(
                "SELECT identity FROM workspace_queue_identity WHERE singleton = 1",
            ).fetchone()["identity"]
            logical_identity = json.dumps(
                [identity, task.repo, "dedup" if task.dedup_key is not None else "task",
                 task.dedup_key if task.dedup_key is not None else task.id],
                separators=(",", ":"),
            )
            creation_prefix = "dispatch-workspace:" + hashlib.sha256(logical_identity.encode()).hexdigest() + ":"
            allocation_rows = conn.execute(
                "SELECT * FROM spawn_reservations WHERE creation_key LIKE ? "
                "ORDER BY allocation_revision DESC, reserved_at DESC, attempt DESC",
                (creation_prefix + "%",),
            ).fetchall()
            latest_allocation = allocation_rows[0] if allocation_rows else (rows[-1] if rows else None)
            previous_revision = latest_allocation["allocation_revision"] if latest_allocation else 1
            revision = previous_revision if allocation_revision is None else allocation_revision
            if revision < previous_revision or (latest_allocation is None and revision != 1):
                raise TaskError("allocation revision must retain the current revision or advance it explicitly")
            new_allocation = revision != previous_revision
            if (
                latest_allocation is not None and latest_allocation["creation_key"] is None
                and latest_allocation["worktree"] is None
                and latest_allocation["state"] not in SpawnState.ACTIVE and not new_allocation
            ):
                raise TaskError("legacy allocation intent is unknown; preserve it for reconciliation")
            if new_allocation and not revision_disposed([
                row for row in (allocation_rows or rows)
                if row["allocation_revision"] == previous_revision
            ]):
                raise TaskError("new allocation revision requires proven disposal of the previous workspace")
            creation_key = creation_prefix + str(revision)
            if task.exclusive_key is not None:
                active = conn.execute(
                    "SELECT * FROM spawn_reservations "
                    "WHERE exclusive_key = ? AND state IN (?, ?, ?, ?) "
                    "AND (exclusive_released = 0 OR task_id = ?) "
                    "ORDER BY reserved_at ASC LIMIT 1",
                    (
                        task.exclusive_key, SpawnState.RESERVING, SpawnState.SPAWNED,
                        SpawnState.COLD, SpawnState.RELEASING, task_id,
                    ),
                ).fetchone()
                if active is not None:
                    if pool_catalog_revision is not None and active["task_id"] != task_id:
                        raise TaskError("exclusive key is held by another task; pool placement is waiting")
                    if active["task_id"] == task_id and active["allocation_revision"] != revision:
                        raise TaskError("active reservation conflicts with requested allocation revision")
                    conn.execute("COMMIT")
                    return queue_session_origin.reservation_record(active, session_origin_transport), False, assigned_pool
            else:
                for row in rows:
                    if row["state"] in SpawnState.ACTIVE:
                        if row["allocation_revision"] != revision:
                            raise TaskError("active reservation conflicts with requested allocation revision")
                        conn.execute("COMMIT")
                        return queue_session_origin.reservation_record(row, session_origin_transport), False, assigned_pool
            from .queue_pool_placement import require_historical_exclusivity, require_legacy_pool_admission
            require_historical_exclusivity(conn, task)
            require_execution_send_reconciliation(
                conn, task_id, exclusive_key=task.exclusive_key, creation_prefix=creation_prefix,
            )
            eligible = task.status == Status.QUEUED and task.owner is None
            if allow_suspended_reembodiment and task.status == Status.SUSPENDED:
                eligible = True
            if not eligible:
                conn.execute("COMMIT")
                raise TaskError(
                    f"task {task_id!r} is {task.status!r} with owner "
                    f"{task.owner!r}; spawn reservation requires queued and unowned"
                )
            if task.status == Status.QUEUED and task.not_before > ts:
                raise TaskError(
                    f"task {task_id!r} is not due until {task.not_before}; "
                    "spawn reservation requires not_before <= now"
                )
            self.require_worker_admission()
            require_legacy_pool_admission(conn, task, pool_catalog_revision)
            selected_pool = None
            if pool_catalog_revision is not None:
                from .queue_pool_placement import select_pool
                if task.hold_reason is not None or task.awaiting_steer:
                    raise TaskError("pool placement is blocked by a hold or pending operator input")
                rejection = self._claim_fence_rejection(
                    conn, conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone(),
                )
                if rejection is not None:
                    raise TaskError("pool placement producer admission was rejected")
                catalog = self._pool_catalog_from_conn(conn, now=ts)
                if catalog.revision != pool_catalog_revision or not catalog.configured_ready:
                    raise TaskError("pool placement requires the current complete configured catalog")
            attempt = (max(r["attempt"] for r in rows) + 1) if rows else 1
            key = spawn_key(task_id, attempt)
            allocation_reservation_key = (
                latest_allocation["allocation_reservation_key"] or latest_allocation["key"]
                if latest_allocation is not None and not new_allocation else key
            )
            carried_worktree = (
                task.target_worktree if pool_catalog_revision is not None and task.target_worktree is not None
                else task.affinity.get("worktree")
            )
            if new_allocation and carried_worktree:
                raise TaskError("explicit target conflicts with a replacement allocation revision")
            worktree_ownership = "targeted" if carried_worktree else None
            carried_session = None
            prior = None
            carried_project = carried_path = carried_host = carried_driver = None
            carried_execution_machine = None
            if latest_allocation is not None and not new_allocation:
                carried_project = latest_allocation["allocation_project"]
            conversation_retired = False
            if (
                carried_worktree is None
                and task.status == Status.SUSPENDED
                and task.owner
                and "/" in task.owner
            ):
                # A suspended task retains its owner (`machine/worktree`) from
                # before suspension -- unlike a fresh queued spawn, this is a
                # REAL, already-checked-out worktree to reuse, not a
                # first-time creation. Without this, `prepare_reusable_worktree`
                # would see an empty `reservation["worktree"]` and create a
                # brand-new worktree, discarding the task's actual context.
                carried_worktree = task.owner.split("/", 1)[1]
                worktree_ownership = "reused"
            if not new_allocation and (task.exclusive_key is not None or rows or allocation_rows):
                if latest_allocation is not None:
                    lineage_column = "creation_key" if latest_allocation["creation_key"] else "task_id"
                    lineage_value = creation_key if latest_allocation["creation_key"] else task_id
                else:
                    lineage_column = "exclusive_key" if task.exclusive_key is not None else "task_id"
                    lineage_value = task.exclusive_key if task.exclusive_key is not None else task_id
                revision_filter = "AND allocation_revision = ? " if latest_allocation is not None else ""
                prior = conn.execute(
                    "SELECT * "
                    "FROM spawn_reservations "
                    f"WHERE {lineage_column} = ? AND worktree IS NOT NULL "
                    f"{revision_filter}"
                    "ORDER BY reserved_at DESC LIMIT 1",
                    (lineage_value, revision) if latest_allocation is not None else (lineage_value,),
                ).fetchone()
                if prior is not None:
                    if carried_worktree and carried_worktree != prior["worktree"]:
                        raise TaskError("explicit target conflicts with retained workspace identity")
                    carried_worktree = prior["worktree"]
                    carried_session = prior["session_handle"]
                    carried_project, carried_path = prior["allocation_project"], prior["worktree_path"]
                    carried_host, carried_driver = prior["creating_host"], prior["driver"]
                    carried_execution_machine = prior["execution_machine"]
                    if carried_session is not None:
                        # rearmed counts as retired too (copilot-extensions#4978):
                        # an operator rearm starts the task over, so its carried
                        # session must never be resumed again.
                        retired = conn.execute(
                            "SELECT 1 FROM spawn_reservations "
                            f"WHERE {lineage_column} = ? AND session_handle = ? "
                            "AND native_release_pending = 0 AND ("
                            "release_requested = 1 AND state IN (?, ?, ?) "
                            # Operator-fenced history retires in any released
                            # state, including deferred rows.
                            "OR conversation_retired = 1 AND startup_fenced = 1"
                            ") LIMIT 1",
                            (
                                lineage_value,
                                carried_session,
                                SpawnState.SETTLED,
                                SpawnState.FAILED,
                                SpawnState.REARMED,
                            ),
                        ).fetchone()
                        if retired is not None:
                            log.info(
                                "reserve_spawn: dropping retired carried session %r "
                                "for %r (task %s, attempt %s); spawning fresh",
                                carried_session, task.exclusive_key, task_id, attempt,
                            )
                            carried_session = None
                            # Distinct from "never had a carried session" --
                            # a retired conversation must not be recovered via
                            # the bridge's worktree-level resume fallback
                            # either: that fallback resumes whatever session
                            # is latest in the worktree DIRECTORY, independent
                            # of this table's own session_handle bookkeeping,
                            # so it would silently resurrect the very
                            # conversation just dropped above.
                            conversation_retired = True
                        else:
                            log.info(
                                "reserve_spawn: carrying session %r forward for %r "
                                "(task %s, attempt %s); will try to resume it",
                                carried_session, task.exclusive_key, task_id, attempt,
                            )
                            # A genuinely fresh, not-yet-retired handle: this
                            # re-verification is authoritative and must never
                            # be overridden by an older marker a prior row
                            # happened to still carry (e.g. attempt 2 recorded
                            # this very session after attempt 1 was itself
                            # retired -- that marker belongs to the conversation
                            # that is gone, not to this new one).
                            conversation_retired = False
                    else:
                        # Handle-less retry: the prior reservation never
                        # recorded a replacement session at all (it failed,
                        # or hasn't recorded one yet), so the retired-
                        # detection re-verification above never had a handle
                        # to check in the first place. Inherit its own
                        # marker verbatim -- it is the only evidence this
                        # attempt has.
                        conversation_retired = bool(prior["conversation_retired"])
                    worktree_ownership = "reused"
            declined_worktree = carried_worktree or (prior["worktree"] if prior is not None else None)
            declined = declined_worktree is not None and conn.execute(
                "SELECT 1 FROM pool_worker_decline_closeouts c"
                " JOIN spawn_reservations s ON s.key=c.reservation_key"
                " WHERE s.creation_key=? AND s.worktree=? LIMIT 1", (creation_key, declined_worktree),
            ).fetchone()
            if declined:
                if task.target_worktree is not None or f"worktree:{declined_worktree}" in task.requires:
                    raise TaskError("declined finalized workspace remains an unsatisfiable explicit target")
                if allocation_revision is not None:
                    raise TaskError("declined finalized workspace cannot reuse a pinned allocation revision")
                if revision >= 2**63 - 1 or any(
                    row["state"] in SpawnState.ACTIVE or row["native_release_pending"]
                    for row in (allocation_rows or rows)
                    if row["allocation_revision"] == revision
                ):
                    raise TaskError("declined allocation revision is not qualified for replacement")
                if task.affinity.get("worktree") == declined_worktree:
                    task = replace(task, affinity={
                        name: value for name, value in task.affinity.items() if name != "worktree"
                    })
                    conn.execute(
                        "UPDATE tasks SET affinity=? WHERE id=?", (json.dumps(task.affinity), task_id),
                    )
                revision += 1
                creation_key = creation_prefix + str(revision)
                new_allocation = True
                carried_worktree = carried_session = None
                carried_path = carried_host = carried_driver = carried_execution_machine = None
                worktree_ownership = None
                conversation_retired = False
                allocation_reservation_key = key
            if carried_worktree is not None:
                cleanup_claims = conn.execute(
                    "SELECT key, task_id, creation_key FROM spawn_reservations "
                    "WHERE worktree = ? AND state IN (?, ?) "
                    "AND conclusion_state = ?",
                    (
                        carried_worktree,
                        SpawnState.FAILED,
                        SpawnState.SETTLED,
                        "pending",
                    ),
                ).fetchall()
                for cleanup_claim in cleanup_claims:
                    previous_task = self._fetch(conn, cleanup_claim["task_id"])
                    if (
                        cleanup_claim["task_id"] == task_id or cleanup_claim["creation_key"] == creation_key
                        or task.dedup_key is not None and previous_task is not None
                        and previous_task.repo == task.repo and previous_task.dedup_key == task.dedup_key
                    ):
                        raise TaskError(
                            f"worktree {carried_worktree!r} has in-flight cleanup {cleanup_claim['key']}; "
                            "allocation identity is retained"
                        )
                    # An independent logical request may reserve its own key,
                    # but cannot inherit a predecessor's cleaning allocation.
                    if task.target_worktree is not None:
                        raise TaskError(
                            f"explicit target worktree {task.target_worktree!r} "
                            f"has in-flight cleanup {cleanup_claim['key']}; target is retained"
                        )
                    if f"worktree:{carried_worktree}" in task.requires:
                        raise TaskError(
                            f"required worktree {carried_worktree!r} "
                            f"has in-flight cleanup {cleanup_claim['key']}; requirement is retained"
                        )
                    carried_worktree = carried_session = None
                    carried_path = carried_host = carried_driver = None
                    carried_execution_machine = None
                    carried_project = latest_allocation["allocation_project"] if latest_allocation else None
                    worktree_ownership = None
                    conversation_retired = False
                    break
            agent_info = None
            if latest_allocation is not None and latest_allocation["driver"] == "ordinary-bridge" and driver != "ordinary-bridge":
                if task.target_worktree is not None or (
                    carried_worktree is not None and f"worktree:{carried_worktree}" in task.requires
                ):
                    raise TaskError("driver transition cannot discard explicit or required target worktree")
                carried_worktree = carried_session = None
                carried_path = carried_host = carried_driver = None
                carried_execution_machine = None
                worktree_ownership = None
            if driver == "ordinary-bridge" and not new_allocation:
                from .ordinary_bridge import carry_agent
                carried_worktree, carried_session, worktree_ownership, agent_info = carry_agent(
                    conn, task, carried_worktree, carried_session, worktree_ownership,
                    conversation_retired, creation_key=creation_key)
                if prior is not None and carried_worktree == prior["worktree"]:
                    allocation_reservation_key = prior["allocation_reservation_key"] or prior["key"]
                else:
                    carried_execution_machine = None
            if pool_catalog_revision is not None:
                resolved_task = replace(
                    task, target_worktree=carried_worktree,
                    affinity={key: value for key, value in task.affinity.items() if key != "worktree"},
                )
                selected_pool = select_pool(
                    conn, resolved_task, catalog.definitions,
                    execution_machine=carried_execution_machine, scoped_admission=self._spawn_admission is not None,
                )
                require_selected_instance(expected_instance, selected_pool)
            effective_driver = (driver if latest_allocation is not None and latest_allocation["driver"] == "ordinary-bridge"
                                else driver or carried_driver)
            if self._spawn_admission is not None:
                self._spawn_admission(task, reserved_by, selected_pool.identity if selected_pool else None, effective_driver,
                                      {"agent_info": json.loads(agent_info)} if agent_info is not None else None)
            conn.execute(
                "INSERT INTO spawn_reservations "
                "(key, task_id, exclusive_key, attempt, state, reserved_by, "
                "session_handle, worktree, inherited_worktree, "
                "worktree_ownership, conversation_retired, allocation_project, worktree_path, "
                "creating_host, driver, reserved_at, updated_at, allocation_revision, "
                "creation_key, allocation_reservation_key, agent_info, execution_machine, allocation_cohort_transport, session_origin_transport) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
                (
                    key,
                    task_id,
                    task.exclusive_key,
                    attempt,
                    SpawnState.RESERVING,
                    reserved_by,
                    carried_session,
                    carried_worktree,
                    carried_worktree,
                    worktree_ownership,
                    int(conversation_retired),
                    carried_project,
                    carried_path,
                    carried_host,
                    effective_driver,
                    ts,
                    ts,
                    revision,
                    creation_key,
                    allocation_reservation_key,
                    agent_info,
                    carried_execution_machine,
                ),
            )
            if driver == "ordinary-bridge" and not new_allocation:
                conn.execute(
                    "UPDATE spawn_reservations SET worktree_writer_requirement=("
                    "SELECT worktree_writer_requirement FROM spawn_reservations "
                    "WHERE key<>? AND creation_key=? AND worktree=? AND worktree_path=? "
                    "AND worktree_writer_requirement IS NOT NULL ORDER BY reserved_at DESC LIMIT 1"
                    ") WHERE key=?",
                    (key, creation_key, carried_worktree, carried_path, key),
                )
            if selected_pool is not None:
                self._retain_pool_relationship_requirement(conn, task, key, driver)
                from .queue_pool_placement import record_pool_claim
                assert pool_catalog_revision is not None and reserved_by is not None
                record_pool_claim(
                    conn, task, selected_pool, key, pool_catalog_revision, ts=ts,
                    startup_timeout=pool_startup_timeout,
                )
                self._audit(
                    conn, task.id, ts=ts, from_status=Status.QUEUED, to_status=Status.CLAIMED,
                    worker=reserved_by, note="pool placement: " + json.dumps(selected_pool.identity),
                )
            from .queue_assignment_cohort import retain_allocation_cohort
            retain_allocation_cohort(conn, task, key=key, original_key=allocation_reservation_key)
            queue_session_origin.retain(conn, task, key=key, requested=session_origin_transport)
            row = conn.execute("SELECT * FROM spawn_reservations WHERE key = ?", (key,)).fetchone()
            assigned_pool = pool_assignment(conn, task_id)
            conn.execute("COMMIT")
        return SpawnReservation._from_row(row), True, assigned_pool

    def _update_reservation(
        self,
        key: str,
        *,
        to_state: str,
        allowed_from: frozenset[str],
        now: float | None = None,
        session_handle: str | None = None,
        startup_complete: bool | None = None,
        expected_startup_revision: int | None = None,
        cooling_token: str | None = None,
        worktree: str | None = None,
        detail: str | None = None,
        conclusion_state: str | None = None,
        conclusion_detail: str | None = None,
        claim_token: str | None = None,
        release_requested: bool = False,
        exclusive_released: bool | None = None,
        preserve_releasing: bool = False,
        guard: Callable[[sqlite3.Row], None] | None = None,
        require_no_native: bool = False,
        pool_startup_retry: dict[str, Any] | None = None,
        in_transaction: Callable[[sqlite3.Connection, sqlite3.Row], None] | None = None,
    ) -> SpawnReservation:
        from .queue import TaskQueue
        assert isinstance(self, TaskQueue)
        ts = self._now(now)
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM spawn_reservations WHERE key = ?", (key,)).fetchone()
            if row is None:
                conn.execute("COMMIT")
                raise TaskError(f"no such reservation: {key}")
            if (
                to_state != row["state"] or startup_complete is False or release_requested
            ):
                from .queue_pool_decline import require_no_pool_decline
                require_no_pool_decline(conn, row["task_id"], reservation_key=key)
            if pool_startup_retry is not None:
                from .queue_pool_startup_retry import prepare_mutation
                if prepare_mutation(
                    self, conn, row, pool_startup_retry,
                    completion=startup_complete, ts=self._now(now),
                ):
                    conn.commit()
                    return SpawnReservation._from_row(row)
            elif startup_complete is not None:
                from .queue_pool_startup_retry import refuse_legacy_retry
                refuse_legacy_retry(conn, key)
            releasing = preserve_releasing and row["state"] == SpawnState.RELEASING
            if worktree is not None and releasing:
                if row["worktree"] is not None and worktree != row["worktree"]:
                    raise TaskError("release completion cannot change its recorded workspace")
            elif worktree is not None:
                from .queue_pool_placement import require_pool_workspace
                task = self._fetch(conn, row["task_id"])
                if task is None:
                    raise TaskError("workspace publication requires the reservation's task")
                require_pool_workspace(conn, task, worktree, row["execution_machine"], driver=row["driver"], reservation_key=key)
            validate_cooling_publication(row, cooling_token, expected_startup_revision)
            if release_requested or to_state in {SpawnState.FAILED, SpawnState.SETTLED, SpawnState.RELEASING}:
                require_no_wake_for_release(self, conn, row)
            if row["state"] not in allowed_from:
                conn.execute("COMMIT")
                raise TaskError(
                    f"reservation {key} is {row['state']!r}, not one of "
                    f"{sorted(allowed_from)} (cannot -> {to_state!r})"
                )
            if (
                expected_startup_revision is not None
                and row["startup_revision"] != expected_startup_revision
            ):
                raise TaskError("startup revision changed before publication")
            if row["startup_fenced"] and (
                startup_complete is False
                or to_state == SpawnState.RESERVING
                or to_state == SpawnState.SPAWNED and row["state"] == SpawnState.COLD
                or session_handle is not None and session_handle != row["session_handle"]
                or worktree is not None and worktree != row["worktree"]
            ):
                raise TaskError("terminal startup is fenced")
            resuming_cold = row["state"] == SpawnState.COLD and to_state == SpawnState.SPAWNED
            if (
                startup_complete is False or to_state == SpawnState.COLD or resuming_cold
            ) and not row["startup_complete"]:
                raise TaskError("previous startup remains incomplete")
            if guard is not None:
                try:
                    guard(row)
                except TaskError:
                    conn.execute("COMMIT")
                    raise
            if require_no_native and row["state"] == SpawnState.RELEASING:
                from .ordinary_native_bindings import reservation_native_identity
                if reservation_native_identity(conn, row) is not None:
                    raise TaskError(
                        f"reservation {key} is 'releasing' with a recorded native identity; "
                        "independently verify exact absence before --confirmed-absent"
                    )
                if conn.execute(
                    "SELECT 1 FROM pool_reservation_bindings WHERE reservation_key=?", (key,),
                ).fetchone() is not None:
                    raise TaskError(
                        "pool release requires independently verified exact absence before force failure"
                    )
            if releasing:
                to_state, exclusive_released = SpawnState.RELEASING, None
            if to_state == SpawnState.DEFERRED and row["release_requested"]:
                conn.execute("COMMIT")
                raise TaskError(f"reservation {key} has pending release (cannot defer)")
            if (
                conclusion_state is not None
                or conclusion_detail is not None
                or claim_token is not None
            ):
                from .cleanup_recovery import validate_recovery
                validate_recovery(self, conn, row)
                _validate_conclusion_claim(
                    row["cleanup_claim_token"],
                    row["cleanup_claim_expires_at"],
                    claim_token,
                    now=ts,
                    required=(
                        row["state"]
                        in {
                            SpawnState.FAILED,
                            SpawnState.SETTLED,
                        }
                        and row["conclusion_state"] == "pending"
                    ),
                )
                if claim_token is not None:
                    newer = _newer_worktree_reservation(conn, row, key)
                    if newer is not None:
                        conn.execute("COMMIT")
                        raise TaskError(f"worktree carried by newer reservation {newer['key']}")
            if worktree is not None:
                if (row["allocation_project"] or row["worktree_path"]) and worktree != row["worktree"]:
                    raise TaskError("recorded workspace identity cannot change")
                cleanup_claims = conn.execute(
                    "SELECT key FROM spawn_reservations "
                    "WHERE key <> ? AND worktree = ? AND state IN (?, ?) "
                    "AND conclusion_state = ?",
                    (
                        key,
                        worktree,
                        SpawnState.FAILED,
                        SpawnState.SETTLED,
                        "pending",
                    ),
                ).fetchall()
                for cleanup_claim in cleanup_claims:
                    conn.execute("COMMIT")
                    raise TaskError(
                        f"worktree {worktree!r} has in-flight cleanup {cleanup_claim['key']}"
                    )
            changed_handle = session_handle is not None and session_handle != row["session_handle"]
            clear_retirement = False
            if session_handle is not None:
                from .queue_pool_placement import pool_native_publication
                task = self._fetch(conn, row["task_id"])
                if task is None:
                    raise TaskError("native publication requires the reservation's task")
                clear_retirement = pool_native_publication(conn, task, row, session_handle, releasing=releasing)
            completion = row["startup_complete"]
            revision = row["startup_revision"]
            if startup_complete is not None:
                completion = int(startup_complete)
            elif to_state == SpawnState.RESERVING or resuming_cold or changed_handle:
                completion = 0
            if startup_complete is False or startup_complete is None and (
                resuming_cold or changed_handle and row["session_handle"] is not None
            ):
                advance_pool_startup(conn, key, self._now(now))
                revision += 1
            if changed_handle and session_handle is not None and session_handle.startswith(
                "script-body:"
            ):
                from .spawn_script_body import _scope_binding

                scope = _scope_binding(session_handle)
                if scope is not None and (
                    scope.get("reservation") != key or scope.get("task") != row["task_id"]
                    or scope.get("revision") != revision or startup_complete is not None
                ):
                    raise TaskError("script scope requires the exact unpublished startup revision")
            try:
                conn.execute(
                    "UPDATE spawn_reservations SET state = ?, updated_at = ?, "
                    "session_handle = CASE WHEN ? IS NOT NULL THEN ? ELSE session_handle END, "
                    "startup_complete = ?, startup_revision = ?, "
                    "conversation_retired = CASE WHEN ? THEN 0 ELSE conversation_retired END, "
                    "cooling_token = CASE WHEN ? IS NOT NULL THEN NULL ELSE cooling_token END, "
                    "worktree = CASE WHEN ? IS NOT NULL THEN ? ELSE worktree END, "
                    "inherited_worktree = CASE "
                    "WHEN inherited_worktree IS NOT NULL THEN inherited_worktree "
                    "WHEN worktree_ownership = 'reused' THEN worktree "
                    "ELSE inherited_worktree END, "
                    "detail = COALESCE(?, detail), "
                    "conclusion_state = CASE WHEN ? IS NOT NULL THEN ? "
                    "ELSE conclusion_state END, "
                    "conclusion_detail = CASE WHEN ? IS NOT NULL THEN ? "
                    "ELSE conclusion_detail END, "
                    "cleanup_claim_expires_at = CASE WHEN ? IS NOT NULL THEN 0 "
                    "ELSE cleanup_claim_expires_at END, "
                    "release_requested = CASE WHEN ? THEN 1 ELSE release_requested END, "
                    "exclusive_released = COALESCE(?, exclusive_released) "
                    "WHERE key = ?",
                    (
                        to_state, ts, session_handle, session_handle,
                        completion, revision,
                        clear_retirement,
                        cooling_token,
                        worktree, worktree,
                        detail, conclusion_state, conclusion_state, conclusion_detail,
                        conclusion_detail, claim_token, 1 if release_requested else 0,
                        None if exclusive_released is None else int(exclusive_released), key,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK")
                raise ExclusiveKeyBusyError(f"{key}: exclusive_key busy: {exc}") from exc
            if to_state in SpawnState.RELEASABLE and row["state"] in SpawnState.ACTIVE:
                latest = conn.execute(
                    "SELECT key FROM spawn_reservations WHERE task_id = ? "
                    "ORDER BY attempt DESC LIMIT 1",
                    (row["task_id"],),
                ).fetchone()
                if latest is not None and latest["key"] == key:
                    conn.execute(
                        "UPDATE tasks SET activity = NULL, activity_updated_at = ? WHERE id = ?",
                        (ts, row["task_id"]),
                    )
            if in_transaction is not None:
                in_transaction(conn, row)
            row = conn.execute("SELECT * FROM spawn_reservations WHERE key = ?", (key,)).fetchone()
            conn.execute("COMMIT")
        return SpawnReservation._from_row(row)

    def record_spawn_allocation(
        self, key: str, project: str, *, worktree_writer_requirement: dict[str, Any] | None = None,
        cohort_transport: str | None = None,
    ) -> SpawnReservation:
        """Bind execution routing before the first non-transactional allocation."""
        from .queue import TaskQueue
        assert isinstance(self, TaskQueue)
        if not isinstance(project, str) or not project.strip():
            raise TaskError("allocation project must be non-empty")
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM spawn_reservations WHERE key=?", (key,)).fetchone()
            if row is None:
                raise TaskError(f"no such reservation: {key}")
            if row["state"] != SpawnState.RESERVING:
                raise TaskError("allocation binding requires a reserving attempt")
            if row["allocation_project"] is not None and row["allocation_project"] != project:
                raise TaskError("recorded allocation project cannot change")
            from .queue_assignment_cohort import bind_allocation_facts
            updated = bind_allocation_facts(
                conn, row, project, cohort_transport=cohort_transport,
                worktree_writer_requirement=worktree_writer_requirement, now=self._now(None),
            )
            conn.execute("COMMIT")
        return SpawnReservation._from_row(updated)

    def fail_spawn(
        self,
        key: str,
        *,
        detail: str | None = None,
        conclusion_state: str | None = None,
        conclusion_detail: str | None = None,
        claim_token: str | None = None,
        force: bool = False,
        confirmed_absent: bool = False,
        release_requested: bool = False,
        now: float | None = None,
    ) -> SpawnReservation:
        """Mark a reservation ``failed`` (spawn failed or lost), releasing the
        task so a fresh attempt may be reserved.

        Repeating the call on an already-failed row is an idempotent metadata
        update, allowing allocation cleanup to remain inspectable after body
        release.

        ``force`` is an explicit, audited operator override for a
        ``releasing`` reservation with neither a recorded ``session_handle``
        nor driver-qualified native identity (including acquisition receipts).
        An unassigned legacy empty attempt may use this age-recovery path.
        A pool-bound attempt requires independently confirmed absence even
        without a handle or receipt; missing identity does not prove no launch.

        ``confirmed_absent`` additionally permits ``force`` to override a
        **handle-carrying** ``releasing`` row once the caller has
        independently established the handle's session/worktree no longer
        exists -- e.g. ``doctor``'s ``orphaned_worktree_gone`` verdict on a
        reservation whose owning task already went terminal, otherwise
        fencing its ``exclusive_key`` forever (copilot-extensions#3025).
        Never widens plain ``force``'s own handle-less eligibility on its
        own -- masking a still-live orphaned worker requires the caller to
        have done the absence check itself.

        ``release_requested`` marks this ``session_handle`` as retired for
        :meth:`reserve_spawn`'s carried-session lookup. Pass ``True`` only
        once independently confirmed gone -- never for an ordinary failure
        where the body might still be alive and worth resuming.

        The eligibility check runs inside the same transaction as the state
        transition (via ``_update_reservation``'s ``guard``), not a separate
        preceding query -- concurrent handle or receipt publication must not
        let ``--force`` race past a live native.
        """
        allowed_from = (SpawnState.ACTIVE - frozenset({SpawnState.RELEASING})) | frozenset(
            {SpawnState.FAILED}
        )
        guard = None
        if force:
            allowed_from = allowed_from | frozenset({SpawnState.RELEASING})

            def guard(row: sqlite3.Row) -> None:
                if (
                    row["state"] == SpawnState.RELEASING
                    and row["session_handle"]
                    and not confirmed_absent
                ):
                    raise TaskError(
                        f"reservation {key} is 'releasing' with a recorded "
                        f"session_handle {row['session_handle']!r} -- pass "
                        "--confirmed-absent if you have independently "
                        "verified it no longer exists (e.g. via "
                        "`agent-dispatch doctor`), or let automatic cleanup/"
                        "`reservations settle` resolve this one instead"
                    )
        return self._update_reservation(
            key,
            to_state=SpawnState.FAILED,
            allowed_from=allowed_from,
            detail=detail,
            conclusion_state=conclusion_state,
            conclusion_detail=conclusion_detail,
            claim_token=claim_token,
            release_requested=release_requested,
            guard=guard,
            require_no_native=force and not confirmed_absent,
            now=now,
        )

    def settle_spawn(
        self,
        key: str,
        *,
        detail: str | None = None,
        conclusion_state: str | None = None,
        conclusion_detail: str | None = None,
        claim_token: str | None = None,
        release_requested: bool = False,
        now: float | None = None,
    ) -> SpawnReservation:
        """Mark a reservation ``settled`` (its task reached a terminal outcome).

        Repeating the call on an already-settled row is an idempotent detail
        update. Once exact body absence is proven, allocation cleanup may remain
        ``pending`` or ``held`` here as inspectable conclusion metadata without
        retaining an active spawn fence.

        ``release_requested`` -- see :meth:`fail_spawn`'s doc: pass ``True``
        only once the caller has independently confirmed the body is gone.
        """
        return self._update_reservation(
            key,
            to_state=SpawnState.SETTLED,
            allowed_from=(SpawnState.ACTIVE - frozenset({SpawnState.RELEASING}))
            | frozenset({SpawnState.SETTLED}),
            detail=detail,
            conclusion_state=conclusion_state,
            conclusion_detail=conclusion_detail,
            claim_token=claim_token,
            release_requested=release_requested,
            now=now,
        )
