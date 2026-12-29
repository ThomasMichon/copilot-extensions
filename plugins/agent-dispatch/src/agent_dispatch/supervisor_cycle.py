"""One ordered supervision cycle; reservation and lifecycle owners stay unchanged."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from .client_errors import DispatchError
from .action_controls import action_inhibited
from .admission_holds import supervisor_inhibited
from .placement_audit_outbox import PlacementAuditOutbox
from .spawn_diagnostics import SpawnDiagnostics, diagnostic_text

if TYPE_CHECKING:
    from .supervisor import Supervisor

log = logging.getLogger("agent-dispatch.supervisor")


def poll_once(self: Supervisor, *, now: float | None = None) -> list[str]:
    now = time.time() if now is None else now
    trace = SpawnDiagnostics(supervisor_id=self.supervisor_id)
    with trace.stage("cycle") as result:
        spawned = _poll(self, now=now, trace=trace)
        result["spawned_count"] = len(spawned)
        return spawned


def _poll(self: Supervisor, *, now: float, trace: SpawnDiagnostics) -> list[str]:
    from . import bridge
    from .embody import EmbodyUnavailable
    from .ordinary_bridge import reserve_for_backend
    from .spawn_factories import SpawnPreparationRetained, request_failed_created_spawn_release
    from .spawn_script_body import complete_proved_script_startups
    from .supervisor_lane_status import RESTART_NATIVE_LANE
    from .supervisor_pool_allocator import begin_cycle, instance_allocation_enabled

    try:
        configured_pool = begin_cycle(self)
    except DispatchError as exc:
        log.warning("managed pool instance admission refused: %s", exc)
        trace.event("scheduling", "blocked", reason="pool_instance_custody_unavailable")
        return []

    def call(name: str, **kwargs: object) -> None:
        with trace.stage(name):
            getattr(self, name)(**kwargs)

    call("reconcile")
    if RESTART_NATIVE_LANE.get():
        with trace.stage("reconcile_script_scope_startups"):
            complete_proved_script_startups(self)
    with trace.stage("finalize_obsolete_closeouts"):
        from .supervisor_relevance_finalize_first import sweep as finalize_obsolete_closeouts

        try:
            finalize_obsolete_closeouts(self)
        except Exception as exc:  # An additive closeout sweep never gates the cycle.
            log.error("relevance finalize-first sweep failed: %s", diagnostic_text(str(exc), trace.secrets))
    call("reconcile_reserving", now=now)
    call("release_requested_bodies", now=now)
    call("bind_headless_owner_sessions")
    call("renew_restricted_grants")
    call("nudge_idle_headless_tasks", now=now)
    call("cool_dormant_bodies")
    call("release_resumed_cold_tasks", now=now)
    call("recover_stranded_cold_reservations")
    call("recover_stranded_releasing_reservations", now=now)
    if self.evaluator is not None:
        call("advance_via_evaluator")
    if self.heartbeat or self.publish_activity:
        call("hold_live_leases")
    if self.recover:
        call("recover_gone")
    if self.consistency_sweep:
        try:
            call("sweep_spawn_consistency")
        except Exception as exc:  # Existing additive sweeps never gate spawning.
            log.error("spawn-consistency sweep failed: %s", diagnostic_text(str(exc), trace.secrets))
        try:
            call("sweep_task_reservation_consistency")
        except Exception as exc:
            log.error("task-reservation consistency sweep failed: %s", diagnostic_text(str(exc), trace.secrets))
    call("redrive_unclaimed_spawns", now=now)
    if self.nudge:
        call("nudge_stalled", now=now)
    if action_inhibited("worker-admission", logger=log):
        trace.event("scheduling", "blocked", reason="worker_admission_inhibited")
        if self.event_wake is not None:
            self.event_wake.acknowledge()
        call("_sync_event_subscriptions")
        return []
    with trace.stage("selection") as selected:
        eligible = list(self._eligible(now))
        pool_enabled = configured_pool and instance_allocation_enabled(
            self.pool_instance, broad_enabled=self.pool_allocation_enabled,
        )
        if configured_pool and not pool_enabled:
            eligible = [task for task in eligible if task.get("source") == "ci-repair"]
            trace.event("scheduling", "blocked", reason="pool_allocation_disabled")
        selected["eligible_count"] = len(eligible)
    legacy_eligible = [task for task in eligible if not configured_pool or task.get("source") == "ci-repair"]
    legacy_needed = not configured_pool or bool(legacy_eligible)
    with trace.stage("failed_spawn_counts"):
        failed_counts = self._failed_spawn_counts() if legacy_needed else {}
    if failed_counts is None:
        log.warning(
            "could not determine failed-spawn counts this cycle; "
            "blocking new spawns rather than risking a retry past "
            "max_attempts (existing active work is unaffected)"
        )
        trace.event("scheduling", "blocked", reason="failed_spawn_counts_unavailable")
        dead_lettered: set[str] = set()
        active = self.max_concurrent
    else:
        with trace.stage("retry_budget") as budget:
            dead_lettered = self._log_dead_lettered(legacy_eligible, failed_counts)
            budget["exhausted_count"] = len(dead_lettered)
        with trace.stage("active_reservations"):
            active = len(self._active_reservations()) if legacy_needed else 0
    spawned: list[str] = []
    # A spawn fn with per-cycle placement state (a fleet provider) starts fresh.
    begin_placement = getattr(self.spawn_fn, "begin_placement_cycle", None)
    if callable(begin_placement):
        begin_placement()
    for task in eligible:
        task_trace = SpawnDiagnostics(
            supervisor_id=self.supervisor_id, cycle_id=trace.cycle_id,
            task_id=task["id"],
            generation=task.get("generation") if type(task.get("generation")) is int else None,
            secrets={"TASK_PROMPT_SECRET": task["prompt"] if isinstance(task.get("prompt"), str) else ""},
        )
        trace.secrets.clear()
        trace.secrets.update(task_trace.secrets)
        if task["id"] in dead_lettered:
            # The existing signature-based warning bounds per-task dead-letter output.
            continue
        if (not configured_pool or task.get("source") == "ci-repair") and active >= self.max_concurrent:
            trace.event("scheduling", "blocked", reason="concurrency_limit",
                        active=active, max_concurrent=self.max_concurrent)
            break
        if self.capacity_gate is not None:
            with task_trace.stage("capacity") as capacity:
                available = self.capacity_gate(task)
                capacity["available"] = bool(available)
            if not available:
                task_trace.event("scheduling", "deferred", reason="no_capacity")
                continue
        try:
            with task_trace.stage("governance_before_reserve") as governance:
                before_reserve = self._recheck_governance("pre-mutation:reserve-spawn")
                governance["status"] = before_reserve.get("status") if before_reserve else None
            if before_reserve is not None and before_reserve.get("status") != "ready":
                task_trace.event("scheduling", "refused", reason="governance_before_reserve")
                log.warning(
                    "supervisor refused reservation at %s: %s (%s)",
                    before_reserve.get("checkpoint"), before_reserve.get("reason"),
                    before_reserve.get("status"),
                )
                break
            if action_inhibited("worker-admission", logger=log):
                task_trace.event("scheduling", "blocked", reason="worker_admission_inhibited")
                break
            if supervisor_inhibited(self, task):
                task_trace.event("scheduling", "blocked", reason="scoped_worker_admission_hold")
                continue
            with task_trace.stage("reserve") as reserved:
                resp = reserve_for_backend(
                    self.client, task, self.supervisor_id,
                    ordinary=getattr(self.spawn_fn, "ordinary_bridge_for", lambda _: False)(task),
                    restricted=getattr(self.spawn_fn, "restricted_bridge_for", lambda _: False)(task),
                    instance=self.pool_instance if pool_enabled else None,
                    startup_timeout=self.reserving_timeout,
                    pool_driver=self._spawn_attribute(task, "pool_placement_driver", "") or None,
                )
                reserved["reserved"] = bool(resp.get("reserved"))
        except DispatchError as exc:
            task_trace.event("scheduling", "deferred", reason="reservation_refused")
            log.warning("reservation refused for task %s: %s", task["id"],
                        diagnostic_text(str(exc), task_trace.secrets))
            continue
        if resp.get("coordinator_launch") and (
            resp["coordinator_launch"].get("ok") or resp["reservation"].get("state") != "failed"
        ):
            task_trace.event("scheduling", "coordinator_launch",
                             ok=bool(resp["coordinator_launch"].get("ok")))
            return spawned + ([task["id"]] if resp["coordinator_launch"].get("ok") else [])
        if not resp.get("reserved"):
            task_trace.event("scheduling", "deferred", reason="reservation_contended")
            continue
        reservation = resp["reservation"]
        key = reservation["key"]
        task_trace.reservation_key = key
        task_trace.creation_key = reservation.get("creation_key")
        active += 1
        try:
            with task_trace.stage("prepare"):
                spawn_task = self._prepare_spawn_task(task, reservation)
        except SpawnPreparationRetained as exc:
            from .workspace_binding import defer_pending_creation

            with task_trace.stage("defer_pending_creation"):
                if defer_pending_creation(self.client, key, exc):
                    active -= 1
            log.error("spawn preparation retained reservation %s for task %s: %s",
                      key, task["id"], diagnostic_text(str(exc), task_trace.secrets))
            continue
        except (DispatchError, EmbodyUnavailable, bridge.BridgeUnavailable) as exc:
            if reservation.get("reservation_pool_bound") is True:
                log.error("pool preparation retained reservation %s: %s", key,
                          diagnostic_text(str(exc), task_trace.secrets))
                continue
            try:
                with task_trace.stage("fail_preparation"):
                    self.client.fail_spawn(key, detail=f"reusable worktree preparation failed: {exc}")
                    active -= 1
            except DispatchError as bookkeeping_error:
                log.error("bookkeeping failed for reservation %s: %s", key,
                          diagnostic_text(str(bookkeeping_error), task_trace.secrets))
            log.warning("spawn preparation failed for task %s (%s): %s", task["id"], key,
                        diagnostic_text(str(exc), task_trace.secrets))
            continue
        with task_trace.stage("governance_before_spawn") as governance:
            before_spawn = self._recheck_governance("pre-mutation:spawn")
            governance["status"] = before_spawn.get("status") if before_spawn else None
        if before_spawn is not None and before_spawn.get("status") != "ready":
            task_trace.event("scheduling", "refused", reason="governance_before_spawn")
            try:
                with task_trace.stage("release_governance"):
                    detail = f"installation governance changed before spawn: {before_spawn.get('reason')}"
                    if spawn_task.get("spawn_worktree_ownership") == "created":
                        self.client.request_spawn_release(
                            key, detail=detail, disposition="failed",
                            finished_startup_revision=reservation.get("startup_revision"),
                        )
                    else:
                        self.client.fail_spawn(key, detail=detail)
            except DispatchError as exc:
                log.error("bookkeeping failed for reservation %s: %s", key,
                          diagnostic_text(str(exc), task_trace.secrets))
            log.warning(
                "supervisor released reservation %s after %s: %s (%s)",
                key, before_spawn.get("checkpoint"), before_spawn.get("reason"),
                before_spawn.get("status"),
            )
            break
        with task_trace.stage("backend") as backend:
            ok, handle = self.spawn_fn(spawn_task)
            backend["ok"] = ok
            if not ok:
                backend["error"] = diagnostic_text(str(handle.get("error", "spawn failed")), task_trace.secrets)
        if ok and not handle.get("session"):
            ok = False
            handle = {
                **handle,
                "error": handle.get("error") or "spawn reported success with no session id",
            }
            task_trace.event("backend_identity", "refused", reason="missing_session")
        try:
            if ok:
                with task_trace.stage("record_spawn"):
                    self.client.record_spawn(
                        key, session_handle=handle.get("session"), worktree=handle.get("worktree"),
                        startup_complete=True, startup_revision=reservation.get("startup_revision"),
                        **({"session_info": handle["session_info"]} if "session_info" in handle else {}),
                    )
                if self.publish_activity:
                    with task_trace.stage("publish_activity"):
                        self.client.set_activity(task["id"], "ACTIVE", reservation_key=key)
                spawned.append(task["id"])
                log.info("spawned embody for task %s (%s)", task["id"], key)
            else:
                detail = handle.get("error", "spawn failed")
                if handle.get("retained") or reservation.get("reservation_pool_bound") is True:
                    task_trace.event("bookkeeping", "retained", reason="explicit_repair_required")
                    log.error("spawn reservation %s retained for explicit repair: %s", key,
                              diagnostic_text(str(detail), task_trace.secrets))
                elif handle.get("deferred"):
                    with task_trace.stage("defer_spawn"):
                        self.client.defer_spawn(
                            key, detail=detail,
                            **({"expected_generation": handle["expected_generation"]}
                               if "expected_generation" in handle else {}),
                        )
                        active -= 1
                    log.info("spawn deferred (carried session busy) for task %s (%s): %s",
                             task["id"], key, diagnostic_text(str(handle.get("error")), task_trace.secrets))
                elif spawn_task.get("spawn_worktree_ownership") == "created" and not handle.get("preserve_workspace"):
                    with task_trace.stage("request_failed_created_spawn_release"):
                        request_failed_created_spawn_release(
                            self.client, key, handle, spawn_task, detail,
                        )
                    log.warning("spawn failed for task %s (%s): %s", task["id"], key,
                                diagnostic_text(str(handle.get("error")), task_trace.secrets))
                else:
                    with task_trace.stage("fail_spawn"):
                        self.client.fail_spawn(key, detail=detail)
                        active -= 1
                    log.warning("spawn failed for task %s (%s): %s", task["id"], key,
                                diagnostic_text(str(handle.get("error")), task_trace.secrets))
        except DispatchError as exc:
            log.error("bookkeeping failed for reservation %s: %s", key,
                      diagnostic_text(str(exc), task_trace.secrets))
        # Optional audit runs only after authoritative settlement, so it can never gate it.
        record_placement_decision(self, task["id"], key, ok, handle)
    if self.event_wake is not None:
        with trace.stage("event_acknowledge"):
            self.event_wake.acknowledge()
    call("_sync_event_subscriptions")
    return spawned


def record_placement_decision(
    self: Supervisor, task_id: str, key: str, ok: bool, handle: dict[str, object],
) -> None:
    """Best-effort: hand the fleet spawn fn's placement decision to the
    nonblocking audit outbox, which appends it as a task event off the cycle."""
    take = getattr(self.spawn_fn, "take_placement_decision", None)
    record = getattr(self.client, "record_placement_decision", None)
    decision = take(task_id) if callable(take) else None
    if not isinstance(decision, dict) or not callable(record):
        return
    decision = {**decision, "spawn_ok": bool(ok), "spawned_on": handle.get("machine")}
    outbox = self.placement_audit
    if outbox is None:
        outbox = self.placement_audit = PlacementAuditOutbox(record)
    if not outbox.submit(key, decision):
        log.debug("placement decision for task %s (%s) omitted (audit sink unavailable or full)",
                  task_id, key)
