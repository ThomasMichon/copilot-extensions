"""Generic embody spawn supervisor -- turn queued tasks into host embody sessions.

The supervisor is the delegation layer's answer to "a queued task should become
exactly one host-side embody autopilot, durably." It sits on top of the
:mod:`~agent_dispatch.queue` **spawn-reservation** primitive (see
``docs/spawn-supervisor.md``) and is deliberately **generic**: no producer- or
consumer-specific logic leaks into it.

Safety is the whole point, so the loop is built around a single hard invariant:

    **A task is spawned only when a fresh spawn reservation is acquired for it.**

Because ``reserve_spawn`` returns ``reserved=False`` whenever an *active*
(``reserving``/``spawned``) reservation already exists for a task, a task that is
already being spawned -- or was spawned and later re-queued (e.g. its lease
expired while the embody is merely slow) -- is **never** spawned a second time.
Lease expiry is *not* treated as death: a re-queued task keeps its ``spawned``
reservation and is skipped, so a slow-but-alive embody can never be
double-spawned (the exact failure this component exists to prevent).

A reservation is released for a **fresh** spawn only when its task reaches a
**terminal** state (``submitted``/``abandoned`` -> ``reconcile`` settles it) or
when an operator explicitly fails it (having confirmed the embody is gone). That
means **auto-recovery of a genuinely dead-but-non-terminal embody is
intentionally NOT done here** -- it requires embody-session *liveness detection*
(so lease expiry can be trusted as death and the supervisor can drive the
heartbeat of a live-but-quiet worker). That liveness-aware slice is future work;
until then, a dead embody's task is held (its ``spawned`` reservation blocks
re-spawn) and surfaced for a human, which is the safe default.
"""

from __future__ import annotations

from agent_procutil.daemon_instances import admit_daemon_instance

import hashlib
import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path  # noqa: F401 -- re-exported; tests patch Path.stat via this module
from typing import Any

import httpx

from .bridge_events import BridgeSubscription, SupervisorEventWake
from .client import DispatchClient
from .client_errors import DispatchError
from .client_cleanup_recovery import HostBoundConclusionClient
from .loop_governance import LoopGovernance
from .placement_audit_outbox import PlacementAuditOutbox
from .queue_records import SpawnState, Status
from .spawn_factories import (  # noqa: F401 -- re-exported for existing call sites/tests
    _FLEET_BODY_PREFIX,
    _LOCAL_BODY_PREFIX,
    AttemptConclusionFn,
    ConclusionFn,
    FleetActivityFn,
    FleetColdFn,
    FleetEndFn,
    FleetVerdictFn,
    LivenessFn,
    LocalAcpSessionFn,
    LocalBodyActivityFn,
    LocalBodyTargetDirFn,
    LocalBodyVerdictFn,
    LocalColdFn,
    LocalEndFn,
    LocalResumeFn,
    NudgeFn,
    RedriveFn,
    SpawnFn,
    SpawnPreparationRetained,
    VerdictFn,
    WorktreeDirectoryPresentFn,
    _default_attempt_conclusion,
    _default_conclusion,
    _default_fleet_activity,
    _default_fleet_cold,
    _default_fleet_end,
    _default_fleet_verdict,
    _default_liveness,
    _default_local_acp_session,
    _default_local_body_activity,
    _default_local_body_target_dir,
    _default_local_body_verdict,
    _default_local_cold,
    _default_local_end,
    _default_local_resume,
    _default_nudge,
    _default_redrive,
    _default_verdict,
    _default_worktree_directory_present,
    _machine_from_owner,
    _parse_fleet_body_handle,
    _parse_local_body_handle,
    _reservation_made_progress,
    _target_directory_missing,
    _worktree_from_owner,
    _worktree_from_reservation,
    make_embody_spawn,
    make_headless_spawn,
    make_label_routed_spawn,
    make_redrive_sender,
    request_failed_created_spawn_release,
)
from .spawn_script_body import (  # noqa: F401 -- compatibility re-exports
    ScriptBodyVerdictFn,
    _cleanup_script_task_file,
    _default_script_body_verdict,
    _parse_script_body_handle,
    _tracking,
    make_script_spawn,
)
from .supervisor_conclusion import (  # noqa: F401 -- re-exported for existing call sites/tests
    _CONCLUSION_COMPLETE,
    _CONCLUSION_HELD,
    _CONCLUSION_MAX_ATTEMPTS,
    _CONCLUSION_PENDING,
    _CONCLUSION_RETRY_BASE_SECONDS,
    _TRANSIENT_CONCLUSION_REASONS,
    _append_conclusion_detail,
    _bounded_cleanup_failure,
    _bounded_component_failure,
    _cleanup_envelope_state,
    _component_retry_meta,
    _conclusion_retry_due,
    _conclusion_retry_meta,
    _conclusion_retry_payload,
    _conclusion_state,
    _hold_pending_cleanup,
    _retired_cleanup_plan,
)
from .supervisor_identity import RestrictedStartupMixin
from .supervisor_relationship_settlement import (
    rearm_claim_held_cleanup,
    settle_completed_relationship,
)
from .supervisor_startup_fence import TerminalStartupMixin

log = logging.getLogger("agent-dispatch.supervisor")
_GOVERNANCE_BACKOFF_SECONDS = 10.0

#: "Provably finished, reconcile() may settle a still-active reservation" --
#: includes COMPLETED (2026-09-28, rubber-duck review): it is Status.COMPLETED
#: that is the TRUE completion terminal now (Status.SUBMITTED is only a
#: worker's unverified claim -- see queue_records.py), but this set had never
#: been updated when COMPLETED was introduced, so a task reaching COMPLETED
#: before its next reconcile() pass permanently fenced its exclusive_key --
#: reconcile() never settled the reservation, and no other sweep covers a
#: RESERVING/SPAWNED/COLD reservation on a COMPLETED task either. Deliberately
#: NOT Status.CONCLUDED: this is the set of statuses whose reservations can
#: be settled by the generic reconcile path.
_TERMINAL = frozenset({Status.SUBMITTED, Status.COMPLETED, Status.ABANDONED})
_LEASED = frozenset({Status.CLAIMED, Status.STARTED})
_CONCLUSION_PER_CYCLE = 10
_COLD_RESUME_RETRY_SECONDS = 300
_MIN_RESERVING_TIMEOUT_SECONDS = 600


def _bridge_creation_nonce(reservation: dict[str, Any]) -> str | None:
    """Bridge's retained creation nonce for an ordinary Bridge-created worker."""
    if reservation.get("driver") != "ordinary-bridge":
        return None
    info = reservation.get("agent_info")
    if isinstance(info, str):
        try:
            info = json.loads(info)
        except ValueError:
            return None
    creation = info.get("creation") if isinstance(info, dict) else None
    created = creation.get("worktree") if isinstance(creation, dict) else None
    nonce = created.get("creation_nonce") if isinstance(created, dict) else None
    if created is None or created.get("id") != reservation.get("worktree"):
        return None
    return nonce if isinstance(nonce, str) and nonce else None

class _ReservationsUnavailable(Exception):
    """The coordinator couldn't be reached to list reservations."""

class Supervisor(RestrictedStartupMixin, TerminalStartupMixin):
    """Reserve -> spawn -> record, with terminal-state reconciliation.

    ``max_concurrent`` caps in-flight spawns. ``max_attempts`` bounds failed spawn
    attempts before a task is **dead-lettered** (held, no longer auto-retried; 0
    disables the bound). ``label_max_attempts`` optionally overrides that bound
    per label; the most permissive matching override wins. ``repo`` scopes the
    lane; ``labels`` restrict spawning to queued tasks carrying at least one of
    them -- the **opt-in** so a supervisor only embodies work explicitly marked
    for autopilot.
    """

    def __init__(
        self,
        client: DispatchClient,
        *,
        spawn_fn: SpawnFn,
        repo: str | None = None,
        labels: Sequence[str] | None = None,
        reject_labels: Sequence[str] | None = None,
        max_concurrent: int = 1,
        max_attempts: int = 3,
        label_max_attempts: Mapping[str, int] | None = None,
        supervisor_id: str | None = None,
        heartbeat: bool = True,
        publish_activity: bool = False,
        recover: bool = True,
        nudge: bool = True,
        reactive: bool = False,
        reactive_interval: float = 2.0,
        stall_seconds: float = 600.0,
        liveness_fn: LivenessFn | None = None,
        verdict_fn: VerdictFn | None = None,
        fleet_verdict_fn: FleetVerdictFn | None = None,
        fleet_activity_fn: FleetActivityFn | None = None,
        local_body_verdict_fn: LocalBodyVerdictFn | None = None,
        local_body_activity_fn: LocalBodyActivityFn | None = None,
        local_acp_session_fn: LocalAcpSessionFn | None = None,
        local_body_target_dir_fn: LocalBodyTargetDirFn | None = None,
        script_body_verdict_fn: ScriptBodyVerdictFn | None = None,
        local_cold_fn: LocalColdFn | None = None,
        local_end_fn: LocalEndFn | None = None,
        local_resume_fn: LocalResumeFn | None = None,
        fleet_cold_fn: FleetColdFn | None = None,
        fleet_end_fn: FleetEndFn | None = None,
        nudge_fn: NudgeFn | None = None,
        idle_nudge_fn: Any | None = None,
        idle_nudge_exempt_labels: Sequence[str] | None = None,
        redrive_fn: RedriveFn | None = None,
        disposable_cli_labels: Sequence[str] | None = None,
        conclusion_fn: ConclusionFn | None = None,
        attempt_conclusion_fn: AttemptConclusionFn | None = None,
        machine: str | None = None,
        pool_instance: tuple[str, str, str] | None = None,
        pool_allocation_enabled: bool = False,
        capacity_gate: Callable[[dict[str, Any]], bool] | None = None,
        worktree_directory_present_fn: WorktreeDirectoryPresentFn | None = None,
        evaluator: Any | None = None,
        evaluator_ref: str | None = None,
        evaluate_limit: int = 100,
        event_wake: SupervisorEventWake | None = None,
        reserving_timeout: float = _MIN_RESERVING_TIMEOUT_SECONDS,
        dormant_grace_seconds: float = 0.0,
        consistency_sweep: bool = True,
    ):
        self.client = client
        self.spawn_fn = spawn_fn
        self.pool_instance = pool_instance
        self.pool_allocation_enabled = pool_allocation_enabled
        self._configured_pool_mode = False
        self.repo = repo
        self.labels = set(labels) if labels else None
        #: Tasks carrying any of these labels belong to another lane; never claimed here.
        self.reject_labels = set(reject_labels or ())
        self.max_concurrent = max(1, int(max_concurrent))
        #: Legacy failed-spawn bound; zero disables dead-lettering.
        self.max_attempts = max(0, int(max_attempts))
        #: Maximum applicable per-label override; otherwise the global bound.
        self.label_max_attempts = {
            str(k): max(0, int(v)) for k, v in (label_max_attempts or {}).items()
        }
        if machine is None:
            from . import remote_dispatch

            machine = remote_dispatch.local_machine()
        self._conclusion_client = HostBoundConclusionClient(client, machine)
        lane_identity = json.dumps(
            {
                "machine": machine,
                "repo": repo,
                "labels": sorted(labels or ()),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        self.supervisor_id = supervisor_id or (
            "supervisor-" + hashlib.sha256(lane_identity.encode()).hexdigest()[:16]
        )
        from .supervisor_pool_allocator import validate_instance
        validate_instance(pool_instance, machine, self.supervisor_id)
        self.heartbeat = heartbeat
        #: Publish exact execution state into coordinator-owned task rows. This
        #: keeps read surfaces pure API queries instead of shelling to bridge.
        self.publish_activity = publish_activity
        #: When True, release the spawn reservation of a *confirmed-gone* embody
        #: so its task can be re-embodied (auto-recovery -- see
        #: :meth:`recover_gone`). Liveness-gated: only a ``gone`` verdict releases;
        #: ``unknown``/``live`` never do. Off restores the hold-for-a-human default.
        self.recover = recover
        #: When True, a confirmed-ALIVE worker that has recorded no progress for
        #: ``stall_seconds`` is nudged (a non-blocking steering message), at most
        #: once per stall window -- prod, don't kill (*nudge-before-recover*).
        self.nudge = nudge
        #: Quiet-but-live window before a nudge. 0 disables nudging.
        self.stall_seconds = max(0.0, float(stall_seconds))
        #: When True, :meth:`poll_once` calls :meth:`sweep_spawn_consistency`
        #: every cycle -- the Phase 10 (review-automation-reliability)
        #: periodic-cadence wiring the sweep's own docstring left as a
        #: follow-up decision. Read-only and additive (see that method), so
        #: this is safe to leave enabled by default; off only for a caller
        #: that wants to invoke the sweep on its own schedule instead.
        self.consistency_sweep = consistency_sweep
        self.liveness_fn = liveness_fn or _default_liveness
        #: Tri-state verdict resolver used by :meth:`recover_gone`. Injectable so
        #: tests drive ``gone``/``live``/``unknown`` deterministically.
        self.verdict_fn = verdict_fn or _default_verdict
        #: Local agent-worktrees directory-presence probe, used **only** by
        #: :meth:`release_requested_bodies`' unleased worktree-only retirement
        #: branch: when ``verdict_fn`` answers ``unknown`` because the task
        #: never captured an ``owner_session_id`` AND its reservation never
        #: recorded a ``session_handle`` either (a RESERVING-stage spawn
        #: failure that never even reached spawning a body -- a spawned body
        #: with a recorded handle must resolve through its own liveness path
        #: instead, never this shortcut), this reservation's own recorded
        #: worktree -- which agent-dispatch itself created on THIS host
        #: (gated on a matching ``creating_host``, since a shared
        #: cross-machine queue's reservation may have been created elsewhere)
        #: -- can still be confirmed gone by checking the local
        #: agent-worktrees registry directly, scoped to the reservation's own
        #: repo project (this daemon is CWD-neutral). Never used to escalate
        #: general claimed/started task liveness GC, where an owner's
        #: worktree may have no agent-worktrees record at all. Injectable for
        #: tests; ``None`` (unresolved probe) never counts as gone.
        self.worktree_directory_present_fn = (
            worktree_directory_present_fn or _default_worktree_directory_present
        )
        #: Tri-state verdict resolver for **headless fleet bodies** (probes the
        #: body's agent-bridge session on its pool host over SSH). Used by
        #: :meth:`recover_gone` (re-embody a confirmed-gone body) and
        #: :meth:`hold_live_leases` (heartbeat a confirmed-live one). Injectable
        #: for tests; ``unknown`` is never treated as death.
        self.fleet_verdict_fn = fleet_verdict_fn or _default_fleet_verdict
        self.fleet_activity_fn = fleet_activity_fn or _default_fleet_activity
        #: Tri-state verdict resolver for a **local headless body** (probes the
        #: body's agent-bridge session on this host, no SSH). Used by
        #: :meth:`recover_gone` (re-embody/free a confirmed-gone local body) and
        #: :meth:`hold_live_leases` (heartbeat a confirmed-live one). Injectable
        #: for tests; ``unknown`` is never treated as death.
        self.local_body_verdict_fn = local_body_verdict_fn or _default_local_body_verdict
        self.local_body_activity_fn = local_body_activity_fn or _default_local_body_activity
        self.local_acp_session_fn = local_acp_session_fn or _default_local_acp_session
        self.local_body_target_dir_fn = local_body_target_dir_fn or _default_local_body_target_dir
        #: Tri-state verdict resolver for a **local deterministic script body**
        #: (PID + process-start-token fence). Used by :meth:`recover_gone`,
        #: :meth:`hold_live_leases`, and :meth:`reconcile_reserving`.
        self.script_body_verdict_fn = script_body_verdict_fn or _default_script_body_verdict
        self.local_cold_fn = local_cold_fn or _default_local_cold
        self.local_end_fn = local_end_fn or _default_local_end
        self.local_resume_fn = local_resume_fn or _default_local_resume
        self.fleet_cold_fn = fleet_cold_fn or _default_fleet_cold
        self.fleet_end_fn = fleet_end_fn or _default_fleet_end
        self._cooled_reservations: set[str] = set()
        self._cold_retry_after: dict[str, float] = {}
        #: Seconds a suspended body stays warm before it is stopped, so a quick
        #: wake reuses the live session instead of a cold resume.
        self.dormant_grace_seconds = max(0.0, float(dormant_grace_seconds))
        #: reservation key -> when this supervisor first saw its task suspended.
        self._dormant_since: dict[str, float] = {}
        #: reservation key -> body incarnation whose grace window is tracked.
        self._dormant_body: dict[str, tuple[Any, Any, Any]] = {}
        self._resume_retry_after: dict[str, float] = {}
        #: Nudge sender used by :meth:`nudge_stalled`. Injectable for tests.
        self.nudge_fn = nudge_fn or _default_nudge
        #: Idle-confirm sender used by :meth:`nudge_idle_headless_tasks`.
        from .idle_confirm import default_idle_confirm_nudge

        self.idle_nudge_fn = idle_nudge_fn or default_idle_confirm_nudge
        #: Labels exempt from the generic idle-confirm nudge (see
        #: :func:`agent_dispatch.idle_confirm.nudge_idle_headless_tasks`): a
        #: recipe/emitter-driven task type already owns its own resume path
        #: (an in-process evaluator, or an external one driven entirely
        #: through this CLI), so an idle STARTED task with no new activity is
        #: its correct resting state, not an unfinished turn -- nudging it
        #: anyway can push the worker toward an unsanctioned resolution
        #: (confirmed live). Default (empty) preserves today's behavior for
        #: genuinely self-tracked work (#3487).
        self.idle_nudge_exempt_labels = set(idle_nudge_exempt_labels or ())
        #: Re-drive sender used when a spawned CLI body is alive but still has
        #: not claimed its queued task after a supervisor/bridge restart.
        self.redrive_fn = redrive_fn or _default_redrive
        #: Push acceleration is optional. The former implementation sampled
        #: Agent Bridge state every two seconds; this path owns one aggregate
        #: local stream and never changes periodic reconciliation correctness.
        self.reactive = reactive
        #: Retained for declaration/CLI compatibility; never drives polling.
        self.reactive_interval = max(0.25, float(reactive_interval))
        #: Explicit label-scoped terminal conclusion policy. Only a terminal
        #: task carrying one of these labels is handed to the disposable CLI
        #: conclusion path; arbitrary CLI worktrees remain untouched.
        self.disposable_cli_labels = set(disposable_cli_labels or ())
        self.conclusion_fn = conclusion_fn or _default_conclusion
        self.attempt_conclusion_fn = attempt_conclusion_fn or _default_attempt_conclusion
        self.machine = machine
        self._event_caller_id = (
            "agent-dispatch:" + hashlib.sha256(self.supervisor_id.encode()).hexdigest()[:24]
        )
        self.event_wake = event_wake or (SupervisorEventWake() if self.reactive else None)
        #: Lazily created nonblocking owner of optional placement-decision audits.
        self.placement_audit: PlacementAuditOutbox | None = None
        #: Maximum age of this supervisor's own handle-less ``reserving`` row.
        #: Spawn is synchronous, so reconciliation cannot observe a live local
        #: allocation from the same process; after restart, a row older than this
        #: bound has no allocator left that can attach durable identity.
        self.reserving_timeout = max(0.0, float(reserving_timeout))
        #: task_id -> last nudge ts (in-memory cooldown so a persistently-quiet
        #: live worker is nudged at most once per stall window, not every cycle).
        self._last_nudge: dict[str, float] = {}
        #: task_id -> last idle-confirm nudge ts (separate from stall nudges).
        self._last_idle_nudge: dict[str, float] = {}
        #: reservation key -> redrive attempted in this supervisor process. A
        #: restarted supervisor may retry; a healthy worker claims promptly.
        self._redriven_spawn_keys: set[str] = set()
        self._admission_cursor = ""
        #: Optional pre-reservation capacity gate. When it returns False for a
        #: task, the task is **skipped this cycle without a reservation** -- so a
        #: transient "no capacity" (e.g. a fleet pool that is entirely asleep)
        #: defers the task instead of burning a spawn attempt toward the
        #: dead-letter bound. Default (None) always admits, preserving the local
        #: spawn behavior exactly.
        self.capacity_gate = capacity_gate
        #: Optional **evaluator** (a producer's lifecycle handler with an
        #: ``evaluate(event) -> [decision]`` method, e.g.
        #: :class:`~agent_dispatch.producers.evaluator.SpecEvaluator`). When set,
        #: :meth:`poll_once` runs :meth:`advance_via_evaluator` each cycle: it feeds
        #: each newly-terminal task's lifecycle event to the evaluator and applies
        #: the resulting decisions (emit a follow-up task). This is the
        #: **service-driven** half of *a-loop-runs-with-or-without-a-service* -- a
        #: standing supervisor advances a domain's loop across events without a
        #: bespoke module. Idempotent: emitted follow-ups carry the evaluator's
        #: ``dedup_key`` (dedup-before-create), and an in-process guard fires each
        #: task's terminal event at most once.
        self.evaluator = evaluator
        self.evaluator_ref = evaluator_ref
        #: Max terminal tasks scanned per evaluator pass (newest first).
        self.evaluate_limit = max(1, int(evaluate_limit))
        #: Task ids whose terminal lifecycle event has already been dispatched to
        #: the evaluator this process (dedup_key is the cross-restart guard).
        self._evaluated: set[str] = set()
        #: Last compact dead-letter signature emitted by this process. Unchanged
        #: task ids, failed counts, and caps stay quiet across poll cycles.
        self._dead_letter_signature: tuple[tuple[str, int, int], ...] = ()
        self._terminal_startup_blocks: set[str] = set()
        self._governance = LoopGovernance()

    def set_governance_recheck_fn(
        self,
        fn: Callable[[str], dict[str, Any]] | None,
    ) -> None:
        """Override the loop-governance recheck callback (tests)."""
        self._governance.set_recheck_fn(fn)

    def _recheck_governance(self, checkpoint: str) -> dict[str, Any] | None:
        return self._governance.recheck(checkpoint)

    # -- helpers -------------------------------------------------------------

    def _eligible(self, now: float) -> list[dict[str, Any]]:
        """Queued, due finite tasks in the lane matching the label opt-in (oldest first).

        Server-side per-label and finite-kind filtering applies before the
        200-row limit. A shared newest-first page could otherwise hide older
        matching tasks behind other lanes' work or standing charters, which only
        explicit attachment admission may select. Deduplicate locally.
        """
        from .admission_page import PAGE_SIZE, next_page
        seen: dict[str, dict[str, Any]] = {}
        saturated = False
        streams: Sequence[str | None] = sorted(self.labels) if self.labels else (None,)
        for label in streams:
            rows = self.client.list(repo=self.repo, status=Status.QUEUED, kind="finite", limit=PAGE_SIZE,
                                    **({"label": label} if label is not None else {}))
            seen.update((t["id"], t) for t in rows)
            saturated |= len(rows) == PAGE_SIZE
        if saturated and isinstance(self.client, DispatchClient):
            try:
                extra, self._admission_cursor = next_page(self.client, self.repo, self._admission_cursor)
                seen.update((t["id"], t) for t in extra)
            except (DispatchError, httpx.TransportError, ValueError) as exc:
                # Old coordinators have no supplemental endpoint. Never
                # replace the bounded head pages or relax an admission check.
                log.warning("supplemental admission candidate page unavailable (%s)", type(exc).__name__)
        else:
            self._admission_cursor = ""
        out: list[dict[str, Any]] = []
        for t in seen.values():
            if t.get("kind", "finite") != "finite":
                continue  # standing charters are never finite executable work
            if (t.get("not_before") or 0) > now:
                continue  # deferred: not due yet
            if t.get("awaiting_steer"):
                continue  # blocked on the operator; Confirm clears this to wake
            if t.get("hold_reason"):
                continue  # operator hold (Phase 1's Pause primitive) blocks re-queue
            if not self._matches_pool(t):
                continue  # not opted in
            if self.reject_labels & set(t.get("labels") or []):
                continue  # rejected label: blocks new claims only, never settling owned tasks
            out.append(t)
        out.sort(key=lambda t: t.get("created_at") or 0)
        return out

    def _matches_pool(self, task: dict[str, Any]) -> bool:
        from .task_execution import permits_allocation
        if not permits_allocation(task):
            return False
        if (self.repo is not None and task.get("repo") != self.repo) or (task.get("source") == "ci-repair" and task.get("origin_ref") != self.supervisor_id):
            return False
        if self.labels is not None and not (self.labels & set(task.get("labels") or [])):
            return False
        if self._configured_pool_mode and task.get("status") != Status.QUEUED:
            from .supervisor_pool_allocator import matches_task
            return matches_task(self, task)
        return True

    def _active_reservations(self) -> list[dict[str, Any]]:
        try:
            reservations = self._pool_reservations(
                state=(f"{SpawnState.RESERVING},{SpawnState.SPAWNED},{SpawnState.RELEASING},{SpawnState.COLD}"),
                strict=True,
            )
            reservations.extend(self._pool_reservations(
                state=f"{SpawnState.FAILED},{SpawnState.SETTLED},{SpawnState.REARMED},{SpawnState.DEFERRED}",
                native_release_pending=True, strict=True,
            ))
            accountable = self._pool_reservations(
                state=",".join(sorted(SpawnState.ACTIVE | SpawnState.RELEASABLE)),
                pool_accountable=True, strict=True,
            )
            accountable_keys = {row["key"] for row in accountable}
            reservations = list({row["key"]: row for row in [*reservations, *accountable]}.values())
        except _ReservationsUnavailable as exc:
            # Capacity-critical: unlike every other _pool_reservations caller
            # (which only skips optional work on an empty result), this count
            # gates whether we spawn MORE work. Treating "couldn't determine"
            # as "zero active" would risk spawning past max_concurrent during
            # an outage. Fail closed instead: report full capacity so this
            # cycle spawns nothing, and retry next interval.
            log.warning(
                "could not determine active reservation count (%s); treating "
                "capacity as exhausted this cycle rather than risking an "
                "over-spawn",
                exc,
            )
            return [{}] * self.max_concurrent
        active: list[dict[str, Any]] = []
        for reservation in reservations:
            try:
                task = self.client.get(reservation["task_id"])
            except DispatchError:
                active.append(reservation)
                continue
            if self._matches_pool(task) and (
                reservation["key"] in accountable_keys
                or reservation.get("native_release_pending")
                or self._reservation_has_live_process(reservation, task)
            ):
                active.append(reservation)
        return active

    def _list_reservations_safe(self, *, strict: bool = False, **kwargs: Any) -> list[dict[str, Any]]:
        """List reservations, treating a transport failure as "none found".

        Every caller of this is one sub-check inside a larger per-cycle
        sweep; an uncaught transport error here previously propagated and
        aborted the *entire* supervision cycle (copilot-extensions#2857),
        silently skipping every other sub-check that same pass. Retry next
        interval instead -- unless ``strict``, in which case a capacity-
        critical caller (see ``_active_reservations``) needs to know
        "unknown" is not the same as "genuinely none" and handles it itself.
        """
        try:
            if self._configured_pool_mode:
                kwargs["pool_instance"] = self.pool_instance
            return self.client.list_reservations(**kwargs)
        except (DispatchError, httpx.TransportError) as exc:
            log.warning("failed to list reservations (%s): %s", kwargs, exc)
            if strict:
                raise _ReservationsUnavailable(str(exc)) from exc
            return []

    def _pool_reservations(
        self,
        *,
        state: str,
        conclusion_state: str | None = None,
        native_release_pending: bool | None = None,
        pool_accountable: bool = False,
        resume_requested: bool | None = None,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        """List reservations filtered server-side to this pool before limit."""
        if not self.labels:
            return self._list_reservations_safe(
                strict=strict,
                state=state,
                repo=self.repo,
                conclusion_state=conclusion_state,
                **({"native_release_pending": native_release_pending} if native_release_pending is not None else {}),
                **({"pool_accountable": True} if pool_accountable else {}),
                resume_requested=resume_requested,
                limit=10000,
            )
        by_key: dict[str, dict[str, Any]] = {}
        for label in self.labels:
            for reservation in self._list_reservations_safe(
                strict=strict,
                state=state,
                repo=self.repo,
                label=label,
                conclusion_state=conclusion_state,
                **({"native_release_pending": native_release_pending} if native_release_pending is not None else {}),
                **({"pool_accountable": True} if pool_accountable else {}),
                resume_requested=resume_requested,
                limit=10000,
            ):
                key = str(reservation.get("key") or "")
                if key:
                    by_key[key] = reservation
        return list(by_key.values())

    def _spawn_requires_reusable_worktree(self, task: dict[str, Any]) -> bool:
        selector = getattr(
            self.spawn_fn,
            "requires_reusable_worktree_for",
            None,
        )
        if callable(selector):
            return bool(selector(task))
        return bool(getattr(self.spawn_fn, "requires_reusable_worktree", False))

    def _spawn_no_pair(self, task: dict[str, Any]) -> bool:
        selector = getattr(self.spawn_fn, "allocation_no_pair_for", None)
        if callable(selector):
            return bool(selector(task))
        return bool(getattr(self.spawn_fn, "allocation_no_pair", False))

    def _spawn_attribute(self, task: dict[str, Any], name: str, default: str) -> str:
        selector = getattr(self.spawn_fn, f"{name}_for", None)
        if callable(selector):
            value = selector(task)
        else:
            value = getattr(self.spawn_fn, name, default)
        return value if isinstance(value, str) and value else default

    def _prepare_spawn_task(self, task: dict[str, Any], reservation: dict[str, Any]) -> dict[str, Any]:
        """Prepare the selected backend's reservation-bound startup facts."""
        ordinary = getattr(self.spawn_fn, "ordinary_bridge_for", None)
        restricted = getattr(self.spawn_fn, "restricted_bridge_for", None)
        if reservation.get("reservation_pool_bound") is True:
            from .supervisor_pool_allocator import prepare_task
            task = prepare_task(
                self.client, task, reservation, instance=self.pool_instance,
                supervisor_id=self.supervisor_id,
                driver=self._spawn_attribute(task, "pool_placement_driver", "ordinary-bridge"),
            )
        if (callable(ordinary) and ordinary(task)) or (callable(restricted) and restricted(task)):
            if reservation.get("reservation_pool_bound") is True:
                return task
            from .supervisor_pool_allocator import prepare_task
            return prepare_task(self.client, task, reservation, instance=self.pool_instance if callable(ordinary) and ordinary(task) else None,
                                supervisor_id=self.supervisor_id)
        if not self._spawn_requires_reusable_worktree(task):
            return task
        from .workspace_binding import prepare_workspace
        return prepare_workspace(self, task, reservation)

    def _reservation_has_live_process(self, reservation: dict[str, Any], task: dict[str, Any]) -> bool:
        if reservation.get("state") in SpawnState.ACTIVE and (
            reservation.get("startup_complete") is not True
            and reservation.get("startup_fenced") is not True
            or reservation.get("cooling_token")
        ):
            self._retain_terminal_startup(reservation, task, "startup or cooling unresolved")
            return True
        if reservation.get("state") == SpawnState.COLD:
            return self._cold_reservation_has_live_process(reservation, task)
        terminal_spawn = (
            task.get("status") in Status.TERMINAL
            and reservation.get("state") == SpawnState.SPAWNED
        )
        if terminal_spawn and (
            not reservation.get("session_handle")
            or reservation.get("session_handle") == f"wt-{reservation.get('worktree')}"
        ):
            self._retain_terminal_startup(reservation, task, "exact body identity unproven")
            return True
        if terminal_spawn and not self._fence_terminal_startup(reservation, task):
            return True
        if reservation.get("state") == SpawnState.RELEASING or terminal_spawn:
            # Release state retains resource ownership independently of process
            # capacity. A process slot is released only after exact absence is
            # proven; unknown or failed probes remain conservatively occupied.
            fleet = _parse_fleet_body_handle(reservation.get("session_handle"))
            if fleet is not None:
                try:
                    return self.fleet_verdict_fn(*fleet) != _tracking().GONE
                except Exception:
                    return True
            local_sid = _parse_local_body_handle(reservation.get("session_handle"))
            if local_sid is not None:
                try:
                    return self.local_body_verdict_fn(local_sid) != _tracking().GONE
                except Exception:
                    return True
            script_handle = _parse_script_body_handle(reservation.get("session_handle"))
            if script_handle is not None:
                _worker_id, pid, start_token, _task_file = script_handle
                try:
                    return self.script_body_verdict_fn(pid, start_token) != _tracking().GONE
                except Exception:
                    return True
            worktree = _worktree_from_reservation(
                reservation,
                task.get("owner"),
            )
            if terminal_spawn and not (worktree and reservation.get("session_handle")):
                return True
            if not worktree:
                return bool(reservation.get("session_handle"))
            machine = self._retained_cli_machine(reservation, task)
            if not machine:
                self._retain_terminal_startup(reservation, task, "exact body location unproven")
                return True
            try:
                return (
                    self.verdict_fn(
                        worktree,
                        machine,
                        reservation["session_handle"],
                    )
                    != _tracking().GONE
                )
            except Exception:
                return True
        if task.get("status") != Status.SUSPENDED:
            return True
        fleet = _parse_fleet_body_handle(reservation.get("session_handle"))
        if fleet is not None:
            try:
                return self.fleet_verdict_fn(*fleet) != _tracking().GONE
            except Exception:
                return True
        local_sid = _parse_local_body_handle(reservation.get("session_handle"))
        if local_sid is not None:
            try:
                return self.local_body_verdict_fn(local_sid) != _tracking().GONE
            except Exception:
                return True
        script_handle = _parse_script_body_handle(reservation.get("session_handle"))
        if script_handle is not None:
            _worker_id, pid, start_token, _task_file = script_handle
            try:
                return self.script_body_verdict_fn(pid, start_token) != _tracking().GONE
            except Exception:
                return True
        # A suspended CLI normally releases its process slot. A pending
        # owner wake for this still-spawned native makes that absence unknown.
        return bool(
            reservation.get("state") == SpawnState.SPAWNED and reservation.get("driver") == "cli"
            and reservation.get("session_handle") and reservation["session_handle"] == task.get("owner_session_id")
            and task.get("resume_requested") and task.get("wake_operation_id")
            and task.get("wake_status") in {"pending", "delivering"}
        )

    def cool_dormant_bodies(self) -> int:
        """Cool dormant bodies through the coordinator-held operation guard."""
        return self._cool_dormant_bodies()

    def nudge_idle_headless_tasks(self, *, now: float | None = None) -> int:
        """Idle is not done. Ask the worker to confirm, then keep going."""
        from .idle_confirm import nudge_idle_headless_tasks as _nudge

        return _nudge(self, now=time.time() if now is None else now)

    def suspend_idle_headless_tasks(self) -> int:
        """Compatibility alias -- idle unfinished workers are nudged, not suspended."""
        return self.nudge_idle_headless_tasks()

    def bind_headless_owner_sessions(self) -> int:
        """Attach held local headless tasks to their durable ACP session id.

        ``local_sid`` (from the ``local-body:<sid>`` handle) is agent-
        bridge's own ephemeral escrow session id, used only to correlate a
        spawn attempt while creating it -- not durable (agent-bridge prunes
        its own ``sessions.db`` aggressively). A caller resolving this task's
        session later needs the bridge-hosted process's real Copilot ACP
        session id instead. Bind that, not the escrow handle -- skip (retry
        next sweep) when it isn't known yet.
        """
        from .supervisor_identity import bind_owner_sessions

        return bind_owner_sessions(self)

    def release_resumed_cold_tasks(self, *, now: float | None = None) -> int:
        """Resume viable cold bodies or release ones whose worktree vanished."""
        now = time.time() if now is None else now
        handled = 0
        for res in self._pool_reservations(state=SpawnState.COLD, resume_requested=True):
            key = str(res.get("key") or "")
            if not key or now < self._resume_retry_after.get(key, 0.0):
                continue
            if res.get("startup_complete") is not True:
                continue
            try:
                task = self.client.get(res["task_id"])
            except DispatchError:
                continue
            owner = task.get("owner")
            if task.get("status") != Status.SUSPENDED or not owner:
                continue
            try:
                current = self.client.get_reservation(key)
            except DispatchError:
                continue
            if current.get("reservation_pool_bound") is True and (
                current.get("reservation_pool_assignment") is not None
                or "reservation_pool_assignment" not in current
            ):
                # The coordinator's retained wake requests current-worker affirmation.
                # A local process-resume return must never perform that acceptance.
                # An adopted legacy binding has no recovery assignment and stays here;
                # record_spawn admits it against its bound pool's lanes first.
                continue
            local_sid = _parse_local_body_handle(res.get("session_handle"))
            if local_sid is None:
                continue
            try:
                target_dir = self.local_body_target_dir_fn(local_sid)
            except Exception:
                log.exception(
                    "failed to resolve target directory for cold session %s",
                    local_sid,
                )
                target_dir = None
            target_missing = (
                _target_directory_missing(target_dir) if target_dir is not None else None
            )
            if target_missing is True:
                try:
                    self._conclusion_client.record_spawn_conclusion(
                        key,
                        conclusion_state=_CONCLUSION_COMPLETE,
                        conclusion_detail=json.dumps(
                            {
                                "action": "already-removed",
                                "reason": "recorded-target-directory-missing",
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    )
                    self.client.release(
                        task["id"],
                        owner,
                        reason=("recorded worktree is missing; released for fresh re-embodiment"),
                    )
                except DispatchError:
                    self._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                    log.exception(
                        "failed to release missing-worktree cold task %s",
                        task["id"],
                    )
                    continue
                self._cooled_reservations.discard(key)
                self._cold_retry_after.pop(key, None)
                self._resume_retry_after.pop(key, None)
                handled += 1
                log.warning(
                    "released suspended task %s after its recorded worktree "
                    "disappeared (%s); durable task state retained for fresh "
                    "re-embodiment",
                    task["id"],
                    target_dir,
                )
                continue
            from .admission_holds import supervisor_resume_inhibited
            if supervisor_resume_inhibited(self, task, current):
                continue
            prompt = (
                f"Task {task['id']} has new durable steering. Resume this same "
                "task and ACP conversation, run `agent-dispatch steer take "
                f"{task['id']} --all`, and continue from the recorded progress. "
                "Do not create a replacement task or worktree."
            )
            try:
                pending = self.client.record_spawn(
                    res["key"],
                    session_handle=res.get("session_handle"),
                    worktree=res.get("worktree"),
                    startup_complete=False,
                    startup_revision=res.get("startup_revision"),
                )
                self._cooled_reservations.discard(str(res["key"]))
                self._cold_retry_after.pop(str(res["key"]), None)
                try:
                    process_resumed = self.local_resume_fn(local_sid, prompt)
                except Exception:
                    self._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                    log.exception(
                        "failed to resume cold local body %s for task %s",
                        local_sid,
                        task.get("id"),
                    )
                    continue
                if not process_resumed:
                    self._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                    continue
                current = self.client.get_reservation(key)
                if current.get("state") == SpawnState.RELEASING:
                    self.client.record_spawn(
                        key, session_handle=res.get("session_handle"),
                        worktree=res.get("worktree"), startup_complete=True,
                        startup_revision=pending.get("startup_revision"),
                    )
                    self._resume_retry_after.pop(key, None)
                    continue
                self.client.resume(
                    task["id"],
                    owner,
                    wake=False,
                    reuse_session=True,
                    expected_owner_session_id=task.get("owner_session_id"),
                    expected_generation=task.get("generation"),
                )
                self.client.record_spawn(
                    res["key"], session_handle=res.get("session_handle"),
                    worktree=res.get("worktree"), startup_complete=True,
                    startup_revision=pending.get("startup_revision"),
                )
                self._resume_retry_after.pop(key, None)
                handled += 1
                log.info(
                    "resumed cold task %s in existing ACP session %s",
                    task.get("id"),
                    local_sid,
                )
            except DispatchError as exc:
                self._resume_retry_after[key] = now + _COLD_RESUME_RETRY_SECONDS
                if "cannot reacquire its exclusive_key" in str(exc):
                    # Expected, retriable: a sibling reservation is currently
                    # using the shared exclusive resource (e.g. the one
                    # headed browser this lane allows). Not an error.
                    log.info(
                        "deferring resume of cold task %s: exclusive_key "
                        "still held by another active reservation",
                        task.get("id"),
                    )
                elif "waiting for a free lane" in str(exc):
                    # An adopted pool body restarts only when its bound pool
                    # has a free lane; the queue refuses atomically until then.
                    log.info("deferring resume of cold task %s: pool is full", task.get("id"))
                else:
                    log.exception(
                        "failed to finalize cold-task resume for %s",
                        task.get("id"),
                    )
        return handled

    def recover_stranded_cold_reservations(self) -> int:
        """See :func:`spawn_cold_recovery.recover_stranded_cold_reservations`."""
        from .spawn_cold_recovery import recover_stranded_cold_reservations as _r

        return _r(self)

    def recover_stranded_releasing_reservations(self, *, now: float | None = None) -> int:
        """See :func:`spawn_releasing_recovery.recover_stranded_releasing_reservations`."""
        from .spawn_releasing_recovery import (
            recover_stranded_releasing_reservations as _r,
        )

        return _r(self, now=now)

    def _reserving_worktree_confirmed_absent(
        self, res: dict[str, Any], task: dict[str, Any], worktree: str
    ) -> bool:
        """Whether ``worktree`` can be **positively** confirmed absent from
        the local ``agent-worktrees`` registry, as a safe escalation path for
        a ``reserving`` reservation whose ``verdict_fn`` liveness check stays
        ``UNKNOWN`` forever.

        Mirrors the identical, already-reviewed escalation
        :meth:`release_requested_bodies` already uses for exactly this tri-
        state gap (confirmed 2026-10-06, reviewed live):
        a bare timeout cannot safely convert ``UNKNOWN`` into permission to
        release, because ``UNKNOWN`` also covers an ordinary resolver
        timeout/transient probe failure, not just genuine absence -- the
        original worker may still be live, and ``reserve_spawn()`` treats a
        failed reservation as immediately retryable, so an unconditional
        release on elapsed time alone risks a second worker launching
        against (or destructively cleaning up) a still-live created
        worktree. Only act on a **positive, identity-bound absence signal**:
        this reservation's own worktree was created by agent-dispatch itself
        on THIS host (never a different supervisor's/machine's worktree --
        checking a remote host's filesystem from here would be meaningless),
        carries no session handle yet (a spawned-but-unclaimed body's real
        liveness is resolved through its own recorded handle elsewhere, never
        bypassed by this worktree-directory-only shortcut), and the local
        ``agent-worktrees`` registry (never ``verdict_fn``'s general owner-
        identity-keyed probe) confirms the directory itself no longer
        exists.
        """
        if (
            res.get("session_handle")
            or task.get("owner") is not None
            or task.get("owner_session_id") is not None
            or res.get("worktree") != worktree
            or res.get("worktree_ownership") != "created"
            or not isinstance(res.get("creating_host"), str)
            or res["creating_host"].casefold() != (self.machine or "").casefold()
        ):
            return False
        try:
            probe_project = res.get("allocation_project")
            if not probe_project:
                return False
            present = self.worktree_directory_present_fn(worktree, probe_project)
        except Exception:
            present = None
        return present is False

    def _fail_unresolved_reserving(
        self, res: dict[str, Any], reason: str, *, worktree: str | None = None
    ) -> bool:
        """Release a ``reserving`` reservation whose worktree is positively
        confirmed absent (see :meth:`_reserving_worktree_confirmed_absent`)
        so a fresh attempt may be reserved (confirmed live, 2026-10-05: a
        worktree-backed reservation whose target worktree never materialized
        on disk at all left ``verdict_fn`` unable to ever return ``gone`` --
        the GONE/LIVE tri-state's own "never treat ignorance as death"
        safety guarantee meant no sweep ever revisited it, holding the
        task's ``exclusive_key`` reservation slot indefinitely).

        ``worktree`` -- the exact worktree whose absence was actually probed
        -- fences ``request_spawn_release``'s atomic mismatch check against
        ``record_spawn_worktree`` replacing the reservation's worktree
        between the probe and this call (the reservation stays ``reserving``
        throughout, so that race is live, not theoretical).
        """
        try:
            age = time.time() - float(res.get("reserved_at") or 0)
        except (TypeError, ValueError):
            age = 0.0
        detail = f"{reason} after {age:.0f}s"
        try:
            if res.get("worktree_ownership") == "created":
                self.client.request_spawn_release(
                    res["key"],
                    detail=detail,
                    disposition="failed",
                    worktree=worktree,
                )
            else:
                self.client.fail_spawn(res["key"], detail=detail)
        except DispatchError:
            log.exception(
                "failed to release unresolved-liveness reserving allocation %s",
                res["key"],
            )
            return False
        return True

    def reconcile_reserving(self, *, now: float | None = None) -> int:
        """Recover pre-launch reservations after a supervisor interruption.

        Ordinary created-agent facts preserve the retained Bridge identity for
        same-handle retry. Unrecorded ordinary creation remains fenced for
        explicit repair, never a timeout-authorized second allocation.
        Legacy worktree-backed reservations retain their liveness recovery:
        confirmed live sessions are promoted, confirmed absence permits a
        retry, and unknown state remains reserved. Their own handle-less launch
        window remains bounded by ``reserving_timeout``.
        """
        reconciled = 0
        for res in self._pool_reservations(state=SpawnState.RESERVING):
            try:
                task = self.client.get(res["task_id"])
            except DispatchError:
                continue
            if not self._matches_pool(task):
                continue
            from .supervisor_pool_startup import supervise_pool_startup

            startup = supervise_pool_startup(self, res, task, now=now)
            if startup is not None:
                reconciled += int(startup)
                continue
            if task.get("status") in _TERMINAL:
                # Absence before a pending launch finishes is not a closed
                # startup. Keep both capacity and resource custody reserved.
                self._retain_terminal_startup(res, task)
                continue
            if res.get("driver") == "restricted-bridge":
                from .admission_holds import supervisor_inhibited
                if not supervisor_inhibited(self, task, res):
                    reconciled += self._reconcile_restricted_start(res, task)
                continue
            if res.get("agent_info") or res.get("driver") == "ordinary-bridge":
                from .ordinary_bridge import reconcile_created
                reconciled += reconcile_created(self, res, task)
                continue
            local_sid = _parse_local_body_handle(res.get("session_handle"))
            if local_sid is not None:
                try:
                    verdict = self.local_body_verdict_fn(local_sid)
                except Exception:
                    verdict = _tracking().UNKNOWN
                if verdict == _tracking().UNKNOWN:
                    continue
                if verdict == _tracking().LIVE:
                    try:
                        activity = self.local_body_activity_fn(local_sid)
                    except Exception:
                        activity = None
                    if activity == "IDLE" and res.get("worktree"):
                        try:
                            self.client.fail_spawn(
                                res["key"],
                                detail=("carried local body is idle and ready for safe resume"),
                            )
                            reconciled += 1
                        except DispatchError:
                            log.exception(
                                "failed to rearm idle reserving body %s",
                                res["key"],
                            )
                        continue
                    if activity not in {"ACTIVE", "STALLED"}:
                        continue
                    try:
                        self.client.record_spawn(
                            res["key"],
                            session_handle=res.get("session_handle"),
                            worktree=res.get("worktree"),
                        )
                        reconciled += 1
                    except DispatchError:
                        log.exception(
                            "failed to promote live reserving body %s",
                            res["key"],
                        )
                    continue
                try:
                    detail = "carried local body confirmed gone while reserving"
                    if res.get("worktree_ownership") == "created":
                        self.client.request_spawn_release(
                            res["key"],
                            detail=detail,
                            disposition="failed",
                        )
                    else:
                        self.client.fail_spawn(
                            res["key"], detail=detail, release_requested=True
                        )
                    reconciled += 1
                except DispatchError:
                    log.exception("failed to release gone reserving body %s", res["key"])
                continue

            script_handle = _parse_script_body_handle(res.get("session_handle"))
            if script_handle is not None:
                worker_id, pid, start_token, _task_file = script_handle
                try:
                    verdict = self.script_body_verdict_fn(pid, start_token)
                except Exception:
                    verdict = _tracking().UNKNOWN
                if verdict == _tracking().UNKNOWN:
                    continue
                if verdict == _tracking().LIVE:
                    try:
                        self.client.record_spawn(
                            res["key"],
                            session_handle=res.get("session_handle"),
                            worktree=res.get("worktree"),
                        )
                        reconciled += 1
                    except DispatchError:
                        log.exception(
                            "failed to promote live reserving script body %s",
                            res["key"],
                        )
                    continue
                try:
                    self.client.fail_spawn(
                        res["key"],
                        detail=(
                            "script body confirmed gone while reserving "
                            f"(worker {worker_id}, pid {pid})"
                        ),
                        release_requested=True,
                    )
                    reconciled += 1
                except DispatchError:
                    log.exception("failed to release gone reserving script body %s", res["key"])
                continue

            worktree = _worktree_from_reservation(res, task.get("owner"))
            if not worktree:
                try:
                    age = time.time() - float(res.get("reserved_at") or 0)
                except (TypeError, ValueError):
                    age = 0.0
                if (
                    self.reserving_timeout <= 0
                    or res.get("reserved_by") != self.supervisor_id
                    or age < self.reserving_timeout
                ):
                    continue
                try:
                    self.client.fail_spawn(
                        res["key"],
                        detail=(
                            f"orphaned reserving allocation has no durable handle after {age:.0f}s"
                        ),
                    )
                    reconciled += 1
                except DispatchError:
                    log.exception(
                        "failed to release orphaned reserving allocation %s",
                        res["key"],
                    )
                continue
            try:
                verdict = self.verdict_fn(
                    worktree,
                    _machine_from_owner(task.get("owner")),
                    task.get("owner_session_id"),
                )
            except Exception:
                verdict = _tracking().UNKNOWN
            if verdict == _tracking().UNKNOWN:
                if self._reserving_worktree_confirmed_absent(res, task, worktree):
                    if self._fail_unresolved_reserving(
                        res,
                        "reserved worktree confirmed absent from the local "
                        "agent-worktrees registry while its owner liveness "
                        "stayed unknown",
                        worktree=worktree,
                    ):
                        reconciled += 1
                continue
            if verdict == _tracking().GONE:
                try:
                    detail = "reserved worktree confirmed without a live worker"
                    if res.get("worktree_ownership") == "created":
                        self.client.request_spawn_release(
                            res["key"],
                            detail=detail,
                            disposition="failed",
                        )
                    else:
                        self.client.fail_spawn(
                            res["key"], detail=detail, release_requested=True
                        )
                    reconciled += 1
                except DispatchError:
                    log.exception(
                        "failed to release gone reserving worktree %s",
                        res["key"],
                    )
                continue
            try:
                session = self.liveness_fn(
                    worktree,
                    _machine_from_owner(task.get("owner")),
                )
            except Exception:
                session = None
            session_id = session.get("session_id") if session else None
            if not isinstance(session_id, str) or not session_id:
                try:
                    age = time.time() - float(res.get("reserved_at") or 0)
                except (TypeError, ValueError):
                    age = 0.0
                if (
                    self.reserving_timeout <= 0
                    or res.get("reserved_by") != self.supervisor_id
                    or age < self.reserving_timeout
                ):
                    continue
                try:
                    detail = (
                        "reserved worktree's owner is live, but no session "
                        f"ever appeared in the worktree after {age:.0f}s"
                    )
                    if res.get("worktree_ownership") == "created":
                        self.client.request_spawn_release(
                            res["key"],
                            detail=detail,
                            disposition="failed",
                        )
                    else:
                        self.client.fail_spawn(res["key"], detail=detail)
                    reconciled += 1
                except DispatchError:
                    log.exception(
                        "failed to release sessionless reserving worktree %s",
                        res["key"],
                    )
                continue
            try:
                self.client.record_spawn(
                    res["key"],
                    session_handle=session_id,
                    worktree=(session or {}).get("worktree_id") or worktree,
                )
                reconciled += 1
            except DispatchError:
                log.exception(
                    "failed to promote live reserving worktree %s",
                    res["key"],
                )
        return reconciled

    def sweep_spawn_consistency(self) -> dict[str, int]:
        """Phase 10's live wiring of
        :mod:`agent_dispatch.spawn_reservation_machine`'s declared
        reservation<->bridge consistency relation and single-assignment
        invariant against this pool's real, current reservation rows.

        Read-only and additive: this never mutates a reservation or a
        task, and it changes no other reconciliation method's behavior --
        it only classifies today's real state and logs any detected
        anomaly, so the declared classification functions are actually
        exercised against live data rather than only proven sound in
        isolation. Called every cycle by :meth:`poll_once` when
        ``consistency_sweep`` is enabled (the default) -- the periodic
        cadence this docstring previously left as a follow-up decision;
        it also remains safe to call directly at any time.

        Liveness is resolved only for reservations carrying a local body
        handle, via the same ``local_body_verdict_fn`` the rest of this
        module already uses, translated through
        :func:`spawn_reservation_machine.verdict_to_bridge_state`. A
        reservation without a local handle, or whose verdict is
        ``unknown``, is skipped (:attr:`ConsistencyTier.NOT_APPLICABLE`)
        rather than guessed at.

        Returns a summary dict: ``checked`` (reservations with a
        resolvable bridge state), ``anomalies`` (count classified as
        :attr:`ConsistencyTier.ANOMALY`), and
        ``assignment_violations`` (task/exclusive-key groups with more
        than one simultaneously ``ACTIVE`` reservation).
        """
        from . import spawn_reservation_machine as srm

        active = self._pool_reservations(state=",".join(sorted(SpawnState.ACTIVE)))
        records = tuple(
            srm.ReservationRecord(
                key=str(res.get("key") or ""),
                task_id=str(res.get("task_id") or ""),
                state=str(res.get("state") or ""),
                exclusive_key=res.get("exclusive_key"),
            )
            for res in active
        )
        violations = srm.violating_assignment_groups(records)
        if violations:
            log.warning(
                "spawn-reservation single-assignment invariant violated for group(s): %s",
                ", ".join(sorted(violations)),
            )

        checked = 0
        anomalies = 0
        for res in active:
            local_sid = _parse_local_body_handle(res.get("session_handle"))
            if local_sid is None:
                continue
            try:
                verdict = self.local_body_verdict_fn(local_sid)
            except Exception:
                verdict = _tracking().UNKNOWN
            bridge_state = srm.verdict_to_bridge_state(verdict)
            if bridge_state is None:
                continue
            checked += 1
            tier = srm.classify_consistency(
                res.get("state"),
                bridge_state,
                worktree_ownership=res.get("worktree_ownership"),
            )
            if tier is srm.ConsistencyTier.ANOMALY:
                anomalies += 1
                log.warning(
                    "spawn-reservation %s: state %r inconsistent with observed bridge state %r",
                    res.get("key"),
                    res.get("state"),
                    bridge_state,
                )
        return {
            "checked": checked,
            "anomalies": anomalies,
            "assignment_violations": len(violations),
        }

    def sweep_task_reservation_consistency(self) -> dict[str, int]:
        """See :func:`task_reservation_consistency.sweep`."""
        from .task_reservation_consistency import sweep as _sweep

        return _sweep(self)

    def _conclude_released_attempt(
        self,
        reservation: dict[str, Any],
        *,
        session_id: str | None,
    ) -> tuple[str, dict[str, Any]]:
        """Conclude only an allocation proven created by this reservation."""
        worktree = reservation.get("worktree")
        if not isinstance(worktree, str) or not worktree:
            return _CONCLUSION_COMPLETE, {
                "action": "skipped",
                "reason": "reservation-has-no-worktree",
            }
        ownership = reservation.get("worktree_ownership")
        if ownership in {"targeted", "reused"}:
            return _CONCLUSION_COMPLETE, {
                "action": "preserved",
                "reason": f"{ownership}-worktree",
            }
        if ownership != "created":
            return _CONCLUSION_HELD, {
                "action": "skipped",
                "reason": "allocation-ownership-unknown",
            }
        creating_host = reservation.get("creating_host")
        if (
            not isinstance(creating_host, str)
            or not creating_host
            or not self.machine
            or creating_host.casefold() != self.machine.casefold()
        ):
            return _CONCLUSION_HELD, {
                "action": "skipped",
                "reason": "foreign-or-unknown-creating-host",
            }
        driver = reservation.get("driver")
        if not isinstance(driver, str) or not driver:
            return _CONCLUSION_HELD, {
                "action": "skipped",
                "reason": "allocation-driver-unknown",
            }
        try:
            provenance = {name: reservation.get(name) for name in ("allocation_project", "worktree_path")}
            if not all(provenance.values()):
                return _CONCLUSION_HELD, {"action": "preserved", "reason": "allocation-provenance-unknown"}
            outcome = self.attempt_conclusion_fn(
                worktree,
                session_id,
                str(reservation.get("allocation_reservation_key") or reservation["key"]),
                driver,
                **({"project": provenance["allocation_project"], "worktree_path": provenance["worktree_path"],
                    "creation_nonce": _bridge_creation_nonce(reservation)}
                   if self.attempt_conclusion_fn is _default_attempt_conclusion else {}),
            )
        except Exception as exc:
            log.exception(
                "attempt conclusion failed for reservation %s",
                reservation.get("key"),
            )
            outcome = {"action": "failed", "reason": str(exc)[:300]}
        if session_id:
            outcome = {**outcome, "acp_session_id": session_id}
        return self._conclusion_state(outcome), outcome

    def _retire_release_for_cleanup(
        self,
        reservation: dict[str, Any],
        *,
        conclusion_state: str,
        cleanup_payload: dict[str, Any],
    ) -> dict[str, Any]:
        encoded = json.dumps(
            cleanup_payload,
            sort_keys=True,
            separators=(",", ":"),
        )
        detail = reservation.get("detail") or "spawn release requested"
        return self.client.retire_spawn(
            reservation["key"],
            exact_absence=True,
            detail=detail,
            conclusion_state=conclusion_state,
            conclusion_detail=encoded,
        )

    # -- pure cleanup-retry / conclusion-classification helpers, extracted to
    # -- supervisor_conclusion.py and re-exposed here so existing
    # -- self._foo(...)/Supervisor._foo(...) call sites keep working -------
    _bounded_cleanup_failure = staticmethod(_bounded_cleanup_failure)
    _component_retry_meta = staticmethod(_component_retry_meta)
    _bounded_component_failure = staticmethod(_bounded_component_failure)
    _hold_pending_cleanup = staticmethod(_hold_pending_cleanup)
    _cleanup_envelope_state = staticmethod(_cleanup_envelope_state)
    _retired_cleanup_plan = staticmethod(_retired_cleanup_plan)

    @staticmethod
    def _validated_cleanup_claim(claim: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        token, reservation = claim.get("claim_token"), claim.get("reservation")
        if not isinstance(token, str) or not token.strip():
            log.warning("cleanup claim protocol error: missing or malformed token")
            raise DispatchError(426, "cleanup claim lacks a valid token")
        if not isinstance(reservation, dict):
            log.warning("cleanup claim protocol error: missing reservation snapshot")
            raise DispatchError(426, "cleanup claim lacks its reservation snapshot")
        return token, reservation

    def release_requested_bodies(self, *, now: float | None = None) -> int:
        """Retire proven-absent bodies and preserve cleanup obligations."""
        now = time.time() if now is None else now
        released = 0
        try:
            rearm_claim_held_cleanup(self)
        except (DispatchError, httpx.TransportError):
            log.warning("claim-held cleanup sweep failed; retrying next cycle", exc_info=True)
        reservations = self._pool_reservations(
            state=(
                f"{SpawnState.RESERVING},{SpawnState.SPAWNED},"
                f"{SpawnState.COLD},{SpawnState.RELEASING}"
            )
        )
        reservations.extend(self._pool_reservations(
            state=f"{SpawnState.FAILED},{SpawnState.SETTLED},{SpawnState.REARMED},{SpawnState.DEFERRED}",
            native_release_pending=True,
        ))
        reservations.extend(self._pool_reservations(
            state=f"{SpawnState.FAILED},{SpawnState.SETTLED}",
            conclusion_state=_CONCLUSION_PENDING,
        ))
        reservations = list({res["key"]: res for res in reservations}.values())
        for res in reservations:
            if not res.get("release_requested"):
                continue
            try:
                task = self.client.get(res["task_id"])
            except DispatchError:
                continue
            if not self._matches_pool(task):
                continue
            from .supervisor_pool_retry import reconcile_retry_completion
            completed_retry = reconcile_retry_completion(self, res, task)
            if completed_retry is not None:
                released += int(completed_retry)
                continue
            from .spawn_releasing_recovery import qualified_handleless_identity, retire_historical_native
            if not res.get("session_handle"):
                current = qualified_handleless_identity(self, res)
                if current is None or not current.get("release_requested"):
                    continue
                res = current
            if res.get("native_release_pending") or (
                res.get("state") in SpawnState.ACTIVE and res.get("reservation_native_session_id")
            ):
                released += retire_historical_native(
                    self, res, task, native_session_id=res.get("reservation_native_session_id"),
                )
                continue
            body_already_released = res.get("state") in SpawnState.RELEASABLE
            if not body_already_released and (
                res.get("startup_complete") is not True and res.get("startup_fenced") is not True
            ):
                self._retain_terminal_startup(res, task, "original startup caller unresolved")
                continue
            can_release = body_already_released
            claim_token: str | None = None
            if body_already_released:
                if not _conclusion_retry_due(res, now):
                    continue
                try:
                    claim = self._conclusion_client.claim_spawn_conclusion_retry(res["key"])
                    if not claim.get("claimed"):
                        continue
                    claim_token, claimed_reservation = self._validated_cleanup_claim(claim)
                    self._conclusion_client.validate_spawn_conclusion_claim(res["key"], claim_token)
                    res = claimed_reservation
                except DispatchError:
                    log.exception("failed to claim or validate cleanup retry for %s", res["key"])
                    continue
            conclusion_session: str | None = None
            released_target_dir: str | None = None
            retry_payload = self._conclusion_retry_payload(res)
            recorded_acp = retry_payload.get("acp_session_id")
            if recorded_acp:
                conclusion_session = str(recorded_acp)
            fleet = _parse_fleet_body_handle(res.get("session_handle"))
            local_sid = _parse_local_body_handle(res.get("session_handle"))
            session_end = retry_payload.get("session_end")
            session_end_pending = (
                isinstance(session_end, dict) and session_end.get("state") == _CONCLUSION_PENDING
            )
            prior_attempts, next_attempt_at = self._conclusion_retry_meta(res)
            cleanup_envelope = isinstance(
                retry_payload.get("worktree_cleanup"),
                dict,
            )
            stored_worktree = retry_payload.get("worktree_cleanup")
            stored_worktree_state = (
                stored_worktree.get("state") if isinstance(stored_worktree, dict) else None
            )
            stored_worktree_outcome = (
                stored_worktree.get("outcome") if isinstance(stored_worktree, dict) else None
            )
            _, session_next_attempt = self._component_retry_meta(session_end)
            _, worktree_next_attempt = self._component_retry_meta(stored_worktree)
            session_due = (
                body_already_released and session_end_pending and session_next_attempt <= now
            )
            worktree_due = (
                body_already_released
                and stored_worktree_state == _CONCLUSION_PENDING
                and worktree_next_attempt <= now
            )
            if body_already_released and not cleanup_envelope:
                if next_attempt_at > now:
                    continue
                if prior_attempts >= _CONCLUSION_MAX_ATTEMPTS:
                    held_payload = self._hold_pending_cleanup(retry_payload)
                    try:
                        self._conclusion_client.record_spawn_conclusion(
                            res["key"],
                            conclusion_state=_CONCLUSION_HELD,
                            conclusion_detail=json.dumps(
                                held_payload,
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                            claim_token=claim_token,
                        )
                    except DispatchError:
                        pass
                    continue
            if session_due and isinstance(session_end, dict):
                cleanup_sid = str(session_end.get("session_id") or local_sid or "")
                try:
                    session_ended = bool(cleanup_sid and self.local_end_fn(cleanup_sid))
                except Exception:
                    session_ended = False
                    log.exception(
                        "failed to retry local session cleanup %s",
                        cleanup_sid,
                    )
                if not session_ended:
                    _, updated_session = self._bounded_component_failure(
                        session_end,
                        now=now,
                    )
                    retry_payload = {
                        **retry_payload,
                        "session_end": updated_session,
                    }
                completed_session_end = {
                    **session_end,
                    "state": _CONCLUSION_COMPLETE,
                }
                if session_ended:
                    retry_payload = {
                        **retry_payload,
                        "session_end": completed_session_end,
                    }
            if body_already_released:
                if conclusion_session is None:
                    conclusion_session = task.get("owner_session_id")
            elif fleet is not None:
                try:
                    verdict = self.fleet_verdict_fn(*fleet)
                except Exception:
                    verdict = _tracking().UNKNOWN
                if verdict == _tracking().UNKNOWN:
                    continue
                if verdict == _tracking().GONE:
                    conclusion_state, cleanup_payload = self._retired_cleanup_plan(
                        res,
                        conclusion_session=conclusion_session,
                    )
                    try:
                        retired = self._retire_release_for_cleanup(
                            res,
                            conclusion_state=conclusion_state,
                            cleanup_payload=cleanup_payload,
                        )
                    except DispatchError:
                        log.exception(
                            "failed to retire absent fleet body %s",
                            res["key"],
                        )
                        continue
                    if conclusion_state == _CONCLUSION_PENDING:
                        reservations.append(retired)
                    released += 1
                    continue
                else:
                    try:
                        can_release = self.fleet_end_fn(*fleet)
                    except Exception:
                        log.exception(
                            "failed to end release-requested fleet body %s",
                            fleet,
                        )
            else:
                if local_sid is not None:
                    try:
                        target_dir = self.local_body_target_dir_fn(local_sid)
                    except Exception:
                        log.exception(
                            "failed to resolve target directory for releasing cold session %s",
                            local_sid,
                        )
                        target_dir = None
                    released_target_dir = target_dir
                    resolved_acp = None
                    if not recorded_acp:
                        try:
                            resolved_acp = self.local_acp_session_fn(local_sid)
                        except Exception:
                            log.exception(
                                "failed to resolve ACP identity for releasing local body %s",
                                local_sid,
                            )
                    conclusion_session = (
                        str(recorded_acp)
                        if recorded_acp
                        else (resolved_acp or task.get("owner_session_id"))
                    )
                    try:
                        verdict = self.local_body_verdict_fn(local_sid)
                    except Exception:
                        verdict = _tracking().UNKNOWN
                    if verdict == _tracking().UNKNOWN:
                        continue
                    if verdict == _tracking().GONE:
                        released_target_missing = (
                            _target_directory_missing(released_target_dir) is True
                            if released_target_dir is not None
                            else False
                        )
                        conclusion_state, cleanup_payload = self._retired_cleanup_plan(
                            res,
                            local_session_id=local_sid,
                            conclusion_session=conclusion_session,
                            target_missing=released_target_missing,
                        )
                        try:
                            retired = self._retire_release_for_cleanup(
                                res,
                                conclusion_state=conclusion_state,
                                cleanup_payload=cleanup_payload,
                            )
                        except DispatchError:
                            log.exception(
                                "failed to retire absent local body %s",
                                res["key"],
                            )
                            continue
                        if conclusion_state == _CONCLUSION_PENDING:
                            reservations.append(retired)
                        released += 1
                        continue
                    else:
                        checkpoint = {
                            **retry_payload,
                            "action": "pending",
                            "reason": "ending-released-body",
                            **({"acp_session_id": conclusion_session} if conclusion_session else {}),
                        }
                        try:
                            self._conclusion_client.record_spawn_conclusion(
                                res["key"],
                                conclusion_state=(
                                    res.get("conclusion_state") or _CONCLUSION_PENDING
                                ),
                                conclusion_detail=json.dumps(
                                    checkpoint, sort_keys=True, separators=(",", ":"),
                                ),
                            )
                        except DispatchError:
                            log.exception(
                                "failed to checkpoint conversation before ending local body %s",
                                local_sid,
                            )
                            continue
                        try:
                            can_release = self.local_end_fn(local_sid)
                        except Exception:
                            log.exception(
                                "failed to end release-requested local body %s",
                                local_sid,
                            )
                else:
                    raw_session = res.get("session_handle")
                    if isinstance(raw_session, str) and raw_session:
                        conclusion_session = raw_session
                    worktree = _worktree_from_reservation(
                        res,
                        task.get("owner"),
                    )
                    if not worktree:
                        can_release = res.get("state") == SpawnState.RESERVING and not res.get(
                            "session_handle"
                        )
                    else:
                        machine = self._retained_cli_machine(res, task) if raw_session else None
                        verdict = _tracking().UNKNOWN
                        if machine:
                            try:
                                verdict = self.verdict_fn(worktree, machine, raw_session)
                            except Exception:
                                log.exception("retained CLI liveness failed for %s", res["key"])
                        if (
                            verdict == _tracking().UNKNOWN
                            and task.get("owner") is None
                            and task.get("owner_session_id") is None
                            and not res.get("session_handle")
                            and res.get("worktree") == worktree
                            and res.get("worktree_ownership") == "created"
                            and isinstance(res.get("creating_host"), str)
                            and res["creating_host"].casefold()
                            == (self.machine or "").casefold()
                        ):
                            # This reservation's own recorded worktree was
                            # created by agent-dispatch itself on THIS host
                            # (embody.prepare_reusable_worktree), so the local
                            # agent-worktrees registry is authoritative for
                            # whether it still exists on disk -- unlike
                            # verdict_fn's general owner-identity-keyed
                            # contract (required for arbitrary claimed tasks
                            # whose worktree may have no agent-worktrees
                            # record at all), an uncaptured owner_session_id
                            # here just means this RESERVING-stage attempt's
                            # spawn failed before any session/claim ever
                            # existed. The `not session_handle` gate matters
                            # separately: a spawned-but-never-claimed body
                            # (or one that yielded after claiming) can ALSO
                            # have owner/owner_session_id both None while
                            # `session_handle` still names a real recorded
                            # body -- that body's actual liveness must be
                            # resolved through its own recorded handle (the
                            # fleet/local-body branches above, or verdict_fn's
                            # ordinary session comparison once claimed), never
                            # bypassed by this worktree-directory-only
                            # shortcut. The creating_host gate matters
                            # separately from the owner-machine check above:
                            # an owner is unset for an unclaimed reservation
                            # regardless of which host actually created the
                            # worktree, so without it a supervisor polling a
                            # shared cross-machine queue could probe its OWN
                            # local registry for a worktree that in fact
                            # lives on a different host and wrongly retire a
                            # still-live remote reservation. Confirm absence
                            # directly (scoped to the same allocation project
                            # this worktree was actually created under, since
                            # this daemon is CWD-neutral) instead of staying
                            # unknown forever.
                            try:
                                # Resolution happens inside this same guarded
                                # block: `_spawn_attribute` can invoke an
                                # I/O-backed `allocation_project_for`
                                # selector (the default headless one calls a
                                # strict registry lookup) that may raise when
                                # a backing registry is unavailable -- that
                                # must degrade this reservation to `unknown`
                                # for this cycle, not abort the whole
                                # `release_requested_bodies` polling pass.
                                probe_project = res.get("allocation_project")
                                present = self.worktree_directory_present_fn(
                                    worktree, probe_project
                                ) if probe_project else None
                            except Exception:
                                present = None
                            if present is False:
                                verdict = _tracking().GONE
                        if verdict == _tracking().GONE:
                            conclusion_state, cleanup_payload = self._retired_cleanup_plan(
                                res,
                                conclusion_session=conclusion_session,
                            )
                            try:
                                retired = self._retire_release_for_cleanup(
                                    res,
                                    conclusion_state=conclusion_state,
                                    cleanup_payload=cleanup_payload,
                                )
                            except DispatchError:
                                log.exception(
                                    "failed to retire absent worktree body %s",
                                    res["key"],
                                )
                                continue
                            if conclusion_state == _CONCLUSION_PENDING:
                                reservations.append(retired)
                            released += 1
                            continue
                        can_release = False
            if not can_release:
                continue
            released_target_missing = (
                _target_directory_missing(released_target_dir) is True
                if released_target_dir is not None
                else False
            )
            if cleanup_envelope and not worktree_due:
                conclusion_state = str(stored_worktree_state or _CONCLUSION_COMPLETE)
                outcome = (
                    stored_worktree_outcome
                    if isinstance(stored_worktree_outcome, dict)
                    else {
                        "action": "pending",
                        "reason": "worktree-cleanup-not-due",
                    }
                )
            elif (
                body_already_released
                and stored_worktree_state
                in {
                    _CONCLUSION_COMPLETE,
                    _CONCLUSION_HELD,
                }
                and isinstance(stored_worktree_outcome, dict)
            ):
                conclusion_state = str(stored_worktree_state)
                outcome = stored_worktree_outcome
            elif released_target_missing:
                outcome = {
                    "action": "already-removed",
                    "reason": "recorded-target-directory-missing",
                }
                conclusion_state = _CONCLUSION_COMPLETE
            elif res.get("conclusion_state") == _CONCLUSION_COMPLETE and not session_end_pending:
                outcome = retry_payload or {
                    "action": "already-removed",
                    "reason": "preconfirmed-before-release",
                }
                conclusion_state = _CONCLUSION_COMPLETE
            elif res.get("conclusion_state") == _CONCLUSION_HELD and not session_end_pending:
                outcome = retry_payload or {
                    "action": "preserved",
                    "reason": "cleanup-held",
                }
                conclusion_state = _CONCLUSION_HELD
            else:
                if not settle_completed_relationship(self, res, task):
                    continue
                if body_already_released:
                    if claim_token is None:
                        continue
                    try:
                        self._conclusion_client.validate_spawn_conclusion_claim(
                            res["key"],
                            claim_token,
                        )
                    except DispatchError:
                        continue
                if retry_payload.get("cleanup_kind") == "terminal":
                    outcome = self._conclude_terminal_worker(
                        res,
                        task,
                        session_override=conclusion_session,
                    ) or {
                        "action": "skipped",
                        "reason": "terminal-cleanup-not-configured",
                    }
                    conclusion_state = self._conclusion_state(outcome)
                else:
                    conclusion_state, outcome = self._conclude_released_attempt(
                        res,
                        session_id=conclusion_session,
                    )
            detail_outcome = outcome
            cleanup_envelope = body_already_released and isinstance(
                retry_payload.get("worktree_cleanup"), dict
            )
            if cleanup_envelope:
                worktree_state = conclusion_state
                outcome = {
                    **retry_payload,
                    "reason": "retired-body-cleanup",
                    "worktree_cleanup": {
                        **retry_payload["worktree_cleanup"],
                        "state": worktree_state,
                        "outcome": detail_outcome,
                    },
                }
                if worktree_state == _CONCLUSION_PENDING and worktree_due:
                    _, updated_worktree = self._bounded_component_failure(
                        outcome["worktree_cleanup"],
                        now=now,
                    )
                    outcome["worktree_cleanup"] = {
                        **updated_worktree,
                        "outcome": detail_outcome,
                    }
                conclusion_state = self._cleanup_envelope_state(outcome)
                outcome["action"] = (
                    "pending"
                    if conclusion_state == _CONCLUSION_PENDING
                    else ("preserved" if conclusion_state == _CONCLUSION_HELD else "complete")
                )
            elif conclusion_state == _CONCLUSION_PENDING:
                conclusion_state, outcome = self._bounded_cleanup_failure(
                    outcome,
                    attempts=prior_attempts,
                    now=now,
                )
            conclusion_detail = json.dumps(
                outcome,
                sort_keys=True,
                separators=(",", ":"),
            )
            try:
                detail = self._append_conclusion_detail(
                    res.get("detail") or "spawn release requested",
                    detail_outcome,
                )
                if body_already_released:
                    self._conclusion_client.record_spawn_conclusion(
                        res["key"],
                        conclusion_state=conclusion_state,
                        conclusion_detail=conclusion_detail,
                        detail=detail,
                        claim_token=claim_token,
                    )
                else:
                    self.client.retire_spawn(
                        res["key"],
                        exact_absence=True,
                        detail=detail,
                        conclusion_state=conclusion_state,
                        conclusion_detail=conclusion_detail,
                    )
                if not body_already_released:
                    released += 1
            except DispatchError:
                log.exception(
                    "failed to settle release-requested reservation %s",
                    res["key"],
                )
        return released

    # -- phases --------------------------------------------------------------

    def _completion_detail(self, task: dict[str, Any]) -> str:
        """Settle-detail for a terminal task, with completion-claim verification.

        Implements *verify-the-completion-claim*: a **goal-bearing** task that
        reaches ``submitted`` is corroborated against what was recorded -- a
        result reference, or at least one progress-log entry. A goal completed
        with **neither** is not trusted at face value: it is flagged in the
        reservation detail and logged, so an empty "done" is **held for review**
        rather than silently accepted. A plain one-shot task (no goal) keeps the
        simple deferred-completion contract.
        """
        status = task.get("status")
        if status not in {Status.SUBMITTED, Status.COMPLETED} or not task.get("goal"):
            return f"task {status}"
        if task.get("result_ref"):
            return "task completed (result-ref recorded)"
        if task.get("result") is not None or task.get("has_result"):
            return "task completed (structured result recorded)"
        try:
            has_progress = bool(self.client.progress_log(task["id"]))
        except DispatchError:
            has_progress = True  # can't read the log -> don't cry wolf
        if has_progress:
            return "task completed (progress recorded)"
        log.warning(
            "task %s completed as a GOAL with no result-ref and no recorded "
            "progress -- completion unverified, flagged for review",
            task["id"],
        )
        return (
            "completion UNVERIFIED: goal-bearing task marked done with no "
            "result-ref and no progress -- held for review"
        )

    def _conclude_terminal_worker(
        self,
        reservation: dict[str, Any],
        task: dict[str, Any],
        *,
        session_override: str | None = None,
    ) -> dict[str, Any] | None:
        """Run the opt-in exact-identity terminal conclusion policy."""
        if not self.disposable_cli_labels.intersection(task.get("labels") or []):
            return None
        worktree = reservation.get("worktree")
        if not isinstance(worktree, str) or not worktree:
            return {"action": "skipped", "reason": "reservation-has-no-worktree"}
        recorded_handle = reservation.get("session_handle")
        bridge_session = (
            _parse_local_body_handle(recorded_handle) if isinstance(recorded_handle, str) else None
        )
        session = session_override or recorded_handle
        if not isinstance(session, str) or not session:
            session = None
        elif bridge_session and session_override is None:
            retry_payload = self._conclusion_retry_payload(reservation)
            recorded_acp = retry_payload.get("acp_session_id")
            try:
                session = (
                    str(recorded_acp)
                    if recorded_acp
                    else self.local_acp_session_fn(bridge_session)
                )
            except Exception:
                log.exception(
                    "ACP session identity lookup failed for bridge session %s",
                    bridge_session,
                )
                session = None
            if not session:
                return {
                    "action": "failed",
                    "reason": "session-identity-unavailable",
                }
        try:
            outcome = self.conclusion_fn(worktree, session)
            if bridge_session and session:
                outcome = {**outcome, "acp_session_id": session}
            return outcome
        except Exception as exc:
            log.exception(
                "terminal conclusion failed for task %s reservation %s",
                task.get("id"),
                reservation.get("key"),
            )
            failure = {"action": "failed", "reason": str(exc)[:300]}
            if bridge_session and session:
                failure["acp_session_id"] = session
            return failure

    def _nudge_terminal_conclusion(self, reservation: dict[str, Any], task: dict[str, Any]) -> bool | None:
        """Reawaken the exact local body; None means policy deferred the attempt."""
        session_id = _parse_local_body_handle(reservation.get("session_handle"))
        worktree = reservation.get("worktree")
        if session_id is None or not isinstance(worktree, str) or not worktree:
            return False
        from .admission_holds import supervisor_resume_inhibited
        if supervisor_resume_inhibited(self, task, reservation):
            return None
        prompt = (
            f"Task {task.get('id')} is already terminal, but managed worktree "
            f"{worktree} is not FINAL. Conclude this same worktree now: finalize "
            "landed work, or explicitly unwind/transfer any outstanding work to "
            "a named tracked objective. Do not create a replacement worktree. "
            "End the turn after the worktree reaches FINAL or the tracked "
            "transfer/blocker is recorded."
        )
        try:
            return bool(self.local_resume_fn(session_id, prompt))
        except Exception:
            log.exception(
                "failed to nudge terminal conclusion for task %s session %s",
                task.get("id"),
                session_id,
            )
            return False

    def _refresh_terminal_session(self, reservation: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
        """Capture an exact live session id before releasing the reservation."""
        if reservation.get("startup_complete") is not True:
            return reservation
        worktree = reservation.get("worktree")
        if not isinstance(worktree, str) or not worktree:
            return reservation
        recorded_session = reservation.get("session_handle")
        if (
            isinstance(recorded_session, str)
            and recorded_session
            and recorded_session != f"wt-{worktree}"
        ):
            return reservation
        durable_session = task.get("owner_session_id")
        raw_completed_by = task.get("completed_by")
        completed_by = _worktree_from_owner(raw_completed_by)
        if (
            isinstance(durable_session, str)
            and durable_session
            and (completed_by is None or completed_by == worktree)
        ):
            session_handle = durable_session
            if isinstance(raw_completed_by, str) and raw_completed_by.startswith("headless-"):
                session_handle = f"{_LOCAL_BODY_PREFIX}{durable_session}"
            try:
                updated = self.client.record_spawn(
                    reservation["key"],
                    session_handle=session_handle,
                    worktree=worktree,
                    startup_complete=True,
                    startup_revision=reservation.get("startup_revision"),
                )
            except DispatchError:
                return reservation
            return updated
        try:
            session = self.liveness_fn(worktree, None)
        except Exception:
            session = None
        if not session:
            return reservation
        session_id = session.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return reservation
        exact_worktree = session.get("worktree_id")
        if not isinstance(exact_worktree, str) or not exact_worktree:
            exact_worktree = worktree
        try:
            updated = self.client.record_spawn(
                reservation["key"],
                session_handle=session_id,
                worktree=exact_worktree,
                startup_complete=True,
                startup_revision=reservation.get("startup_revision"),
            )
        except DispatchError:
            return reservation
        return updated

    # -- pure terminal-conclusion classification helpers, extracted to
    # -- supervisor_conclusion.py; re-exposed for existing call sites -------
    _conclusion_state = staticmethod(_conclusion_state)
    _append_conclusion_detail = staticmethod(_append_conclusion_detail)
    _conclusion_retry_payload = staticmethod(_conclusion_retry_payload)
    _conclusion_retry_meta = staticmethod(_conclusion_retry_meta)

    def _exclusive_terminal_release_ready(
        self,
        reservation: dict[str, Any],
        task: dict[str, Any],
        *,
        policy_applies: bool,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Require body conclusion before releasing an exclusive reservation."""
        local_sid = _parse_local_body_handle(reservation.get("session_handle"))
        if not reservation.get("exclusive_key") and not (policy_applies and local_sid is not None):
            return True, None

        fleet = _parse_fleet_body_handle(reservation.get("session_handle"))
        if fleet is not None:
            try:
                verdict = self.fleet_verdict_fn(*fleet)
            except Exception:
                verdict = _tracking().UNKNOWN
            if verdict == _tracking().UNKNOWN:
                return False, None
            if verdict == _tracking().GONE:
                return True, None
            try:
                return self.fleet_end_fn(*fleet), None
            except Exception:
                log.exception(
                    "failed to end terminal exclusive fleet body %s for task %s",
                    fleet,
                    task.get("id"),
                )
                return False, None

        if local_sid is not None:
            try:
                verdict = self.local_body_verdict_fn(local_sid)
            except Exception:
                verdict = _tracking().UNKNOWN
            if verdict == _tracking().UNKNOWN:
                return False, None
            if verdict == _tracking().GONE and not policy_applies:
                return True, None
            if policy_applies:
                if verdict != _tracking().GONE:
                    try:
                        if self.local_body_activity_fn(local_sid) != "IDLE":
                            return False, None
                    except Exception:
                        return False, None
                attempts, next_attempt_at = self._conclusion_retry_meta(reservation)
                now = time.time()
                if attempts >= _CONCLUSION_MAX_ATTEMPTS or next_attempt_at > now:
                    return False, None
                prior_payload = self._conclusion_retry_payload(reservation)
                acp_session = prior_payload.get("acp_session_id")
                if not acp_session:
                    try:
                        acp_session = self.local_acp_session_fn(local_sid)
                    except Exception:
                        acp_session = None
                if not acp_session:
                    attempts += 1
                    failure = {
                        "action": "failed",
                        "reason": "session-identity-unavailable",
                        "attempts": attempts,
                        "next_attempt_at": now
                        + min(
                            300,
                            _CONCLUSION_RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)),
                        ),
                    }
                    try:
                        self._conclusion_client.record_spawn_conclusion(
                            reservation["key"],
                            conclusion_state=(
                                _CONCLUSION_HELD
                                if attempts >= _CONCLUSION_MAX_ATTEMPTS
                                else _CONCLUSION_PENDING
                            ),
                            conclusion_detail=json.dumps(
                                failure,
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                        )
                    except DispatchError:
                        pass
                    return False, None
                checkpoint = {
                    "action": "pending",
                    "reason": "ending-terminal-body",
                    "acp_session_id": str(acp_session),
                    "attempts": attempts,
                    "next_attempt_at": 0,
                }
                try:
                    self._conclusion_client.record_spawn_conclusion(
                        reservation["key"],
                        conclusion_state=_CONCLUSION_PENDING,
                        conclusion_detail=json.dumps(
                            checkpoint,
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    )
                except DispatchError:
                    return False, None
                try:
                    ended = self.local_end_fn(local_sid)
                except Exception:
                    log.exception(
                        "failed to end terminal disposable local body %s for task %s",
                        local_sid,
                        task.get("id"),
                    )
                    ended = False
                if not ended:
                    attempts += 1
                    failure = {
                        **checkpoint,
                        "action": "failed",
                        "reason": "terminal-body-end-failed",
                        "attempts": attempts,
                        "next_attempt_at": now
                        + min(
                            300,
                            _CONCLUSION_RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)),
                        ),
                    }
                    try:
                        self._conclusion_client.record_spawn_conclusion(
                            reservation["key"],
                            conclusion_state=(
                                _CONCLUSION_HELD
                                if attempts >= _CONCLUSION_MAX_ATTEMPTS
                                else _CONCLUSION_PENDING
                            ),
                            conclusion_detail=json.dumps(
                                failure,
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                        )
                    except DispatchError:
                        pass
                    return False, None
                outcome = self._conclude_terminal_worker(
                    reservation,
                    task,
                    session_override=str(acp_session),
                )
                return True, outcome
            if task.get("status") in {Status.SUBMITTED, Status.COMPLETED} and task.get("completed_by"):
                try:
                    if self.local_body_activity_fn(local_sid) == "IDLE":
                        return True, None
                except Exception:
                    pass
            try:
                return self.local_end_fn(local_sid), None
            except Exception:
                log.exception(
                    "failed to end terminal exclusive local body %s for task %s",
                    local_sid,
                    task.get("id"),
                )
                return False, None

        worktree = _worktree_from_reservation(reservation, task.get("owner"))
        if not worktree:
            return reservation.get("state") == SpawnState.RESERVING, None
        machine = self._retained_cli_machine(reservation, task)
        if not machine:
            return False, None
        try:
            verdict = self.verdict_fn(
                worktree,
                machine,
                reservation.get("session_handle"),
            )
        except Exception:
            verdict = _tracking().UNKNOWN
        if verdict == _tracking().GONE:
            return True, None
        if verdict == _tracking().UNKNOWN or not policy_applies:
            return False, None
        outcome = self._conclude_terminal_worker(reservation, task)
        return self._conclusion_state(outcome or {}) == _CONCLUSION_COMPLETE, outcome

    def reconcile(self) -> int:
        """Settle ``spawned`` reservations whose task reached a terminal state.

        This is the *only* automatic release of a reservation -- and only for a
        provably-finished task -- so it can never free a still-running spawn for a
        double-launch. Verification-gated submissions remain recoverable until
        accepted or abandoned. Returns the number settled.
        """
        settled = 0
        reservations = self._pool_reservations(
            state=(f"{SpawnState.RESERVING},{SpawnState.SPAWNED},{SpawnState.COLD}")
        )
        reservations.extend(
            self._pool_reservations(
                state=SpawnState.SETTLED,
                conclusion_state=_CONCLUSION_PENDING,
            )[:_CONCLUSION_PER_CYCLE]
        )
        now = time.time()
        for res in reservations:
            if (
                res.get("release_requested")
                and isinstance(self._conclusion_retry_payload(res).get("worktree_cleanup"), dict)
            ):
                continue
            try:
                task = self.client.get(res["task_id"])
            except DispatchError:
                continue  # task vanished; leave the reservation for a human
            terminal = _TERMINAL - {Status.SUBMITTED} if task.get("require_verification") else _TERMINAL
            if task.get("status") in terminal:
                if res.get("state") == SpawnState.RESERVING:
                    self._retain_terminal_startup(res, task)
                    continue
                conclusion_claim_token: str | None = None
                if (
                    res.get("worktree_ownership") == "created"
                    and res.get("state") != SpawnState.SETTLED
                ):
                    if not self._fence_terminal_startup(res, task):
                        continue
                    if not settle_completed_relationship(self, res, task):
                        continue
                    try:
                        if res.get("state") != SpawnState.RELEASING:
                            self.client.request_spawn_release(
                                res["key"],
                                detail=self._completion_detail(task),
                                disposition="settled",
                            )
                    except DispatchError:
                        log.exception(
                            "could not fence terminal allocation cleanup for %s",
                            res["key"],
                        )
                    continue
                prior_attempts = 0
                exclusive = bool(res.get("exclusive_key"))
                policy_applies = bool(
                    self.disposable_cli_labels.intersection(task.get("labels") or [])
                )
                if (
                    policy_applies
                    and res.get("state") != SpawnState.SETTLED
                    and res.get("conclusion_state")
                    in {
                        _CONCLUSION_PENDING,
                        _CONCLUSION_HELD,
                    }
                ):
                    prior_attempts, next_attempt_at = self._conclusion_retry_meta(res)
                    if res.get("conclusion_state") == _CONCLUSION_HELD:
                        continue
                    if next_attempt_at > now:
                        continue
                    if prior_attempts >= _CONCLUSION_MAX_ATTEMPTS:
                        try:
                            self._conclusion_client.record_spawn_conclusion(
                                res["key"],
                                conclusion_state=_CONCLUSION_HELD,
                                conclusion_detail=res.get("conclusion_detail") or "{}",
                            )
                        except DispatchError:
                            pass
                        continue
                if policy_applies and res.get("state") != SpawnState.SETTLED:
                    res = self._refresh_terminal_session(res, task)
                if res.get("state") in {SpawnState.SPAWNED, SpawnState.COLD} and not (
                    self._fence_terminal_startup(res, task)
                ):
                    continue
                if not settle_completed_relationship(self, res, task):
                    continue
                local_sid = _parse_local_body_handle(res.get("session_handle"))
                if (
                    policy_applies
                    and local_sid is not None
                    and res.get("state") != SpawnState.SETTLED
                ):
                    try:
                        body_verdict = self.local_body_verdict_fn(local_sid)
                    except Exception:
                        body_verdict = _tracking().UNKNOWN
                    try:
                        body_activity = self.local_body_activity_fn(local_sid)
                    except Exception:
                        body_activity = None
                    if body_verdict != _tracking().GONE and body_activity != "IDLE":
                        if body_verdict == _tracking().LIVE:
                            continue
                        attempts = prior_attempts + 1
                        checkpoint = {
                            **self._conclusion_retry_payload(res),
                            "action": "skipped",
                            "reason": (
                                "body-not-idle"
                                if body_verdict == _tracking().LIVE
                                else "body-liveness-unknown"
                            ),
                            "liveness": body_verdict,
                            "activity": body_activity,
                            "attempts": attempts,
                            "next_attempt_at": now
                            + min(
                                300,
                                _CONCLUSION_RETRY_BASE_SECONDS * (2 ** max(0, attempts - 1)),
                            ),
                        }
                        state = (
                            _CONCLUSION_HELD
                            if attempts >= _CONCLUSION_MAX_ATTEMPTS
                            else _CONCLUSION_PENDING
                        )
                        try:
                            self._conclusion_client.record_spawn_conclusion(
                                res["key"],
                                conclusion_state=state,
                                conclusion_detail=json.dumps(
                                    checkpoint,
                                    sort_keys=True,
                                    separators=(",", ":"),
                                ),
                            )
                        except DispatchError:
                            pass
                        continue
                if (
                    res.get("state") == SpawnState.SETTLED
                    and res.get("conclusion_state") == _CONCLUSION_PENDING
                ):
                    ready, preconcluded = True, None
                else:
                    gone_local_sid: str | None = None
                    gone_conclusion_session: str | None = None
                    gone_target_missing = False
                    exact_gone = False
                    fleet = _parse_fleet_body_handle(res.get("session_handle"))
                    if fleet is not None:
                        try:
                            exact_gone = self.fleet_verdict_fn(*fleet) == _tracking().GONE
                        except Exception:
                            exact_gone = False
                    elif local_sid is not None:
                        try:
                            exact_gone = self.local_body_verdict_fn(local_sid) == _tracking().GONE
                        except Exception:
                            exact_gone = False
                        if exact_gone:
                            gone_local_sid = local_sid
                            try:
                                target_dir = self.local_body_target_dir_fn(local_sid)
                            except Exception:
                                target_dir = None
                            gone_target_missing = (
                                _target_directory_missing(target_dir) is True
                                if target_dir is not None
                                else False
                            )
                            try:
                                gone_conclusion_session = self.local_acp_session_fn(
                                    local_sid
                                ) or task.get("owner_session_id")
                            except Exception:
                                gone_conclusion_session = task.get("owner_session_id")
                    else:
                        worktree = _worktree_from_reservation(
                            res,
                            task.get("owner"),
                        )
                        if worktree:
                            try:
                                exact_gone = (
                                    self.verdict_fn(
                                        worktree,
                                        _machine_from_owner(task.get("owner")),
                                        task.get("owner_session_id"),
                                    )
                                    == _tracking().GONE
                                )
                            except Exception:
                                exact_gone = False
                            if exact_gone:
                                raw_session = res.get("session_handle")
                                gone_conclusion_session = (
                                    raw_session if isinstance(raw_session, str) else None
                                )
                    if exact_gone:
                        try:
                            releasing = self.client.request_spawn_release(
                                res["key"],
                                detail=self._completion_detail(task),
                                disposition="settled",
                            )
                            conclusion_state, cleanup_payload = self._retired_cleanup_plan(
                                releasing,
                                local_session_id=gone_local_sid,
                                conclusion_session=gone_conclusion_session,
                                target_missing=gone_target_missing,
                                cleanup_kind="terminal",
                            )
                            self.client.retire_spawn(
                                res["key"],
                                exact_absence=True,
                                detail=self._completion_detail(task),
                                conclusion_state=conclusion_state,
                                conclusion_detail=json.dumps(
                                    cleanup_payload,
                                    sort_keys=True,
                                    separators=(",", ":"),
                                ),
                            )
                        except DispatchError:
                            log.exception(
                                "failed to retire terminal absent body %s",
                                res["key"],
                            )
                            continue
                        settled += 1
                        if conclusion_state == _CONCLUSION_PENDING:
                            self.release_requested_bodies()
                        continue
                    ready, preconcluded = self._exclusive_terminal_release_ready(
                        res,
                        task,
                        policy_applies=policy_applies,
                    )
                if not ready:
                    continue
                local_sid = _parse_local_body_handle(res.get("session_handle"))
                script_handle = _parse_script_body_handle(res.get("session_handle"))
                if script_handle is not None:
                    _worker_id, _pid, _start_token, task_file = script_handle
                    _cleanup_script_task_file(task_file)
                if (
                    not exclusive
                    and local_sid is not None
                    and res.get("state") != SpawnState.SETTLED
                    and not policy_applies
                ):
                    try:
                        verdict = self.local_body_verdict_fn(local_sid)
                    except Exception:
                        verdict = _tracking().UNKNOWN
                    if verdict == _tracking().UNKNOWN:
                        continue
                    try:
                        ended = self.local_end_fn(local_sid)
                    except Exception:
                        log.exception(
                            "failed to end terminal local body %s for task %s",
                            local_sid,
                            task.get("id"),
                        )
                        continue
                    if not ended:
                        continue
                detail = self._completion_detail(task)
                if res.get("state") == SpawnState.SETTLED:
                    if not policy_applies or res.get("conclusion_state") != _CONCLUSION_PENDING:
                        continue
                    if not _conclusion_retry_due(res, now):
                        continue
                    try:
                        claim = self._conclusion_client.claim_spawn_conclusion_retry(res["key"])
                        if not claim.get("claimed"):
                            continue
                        conclusion_claim_token, claimed = self._validated_cleanup_claim(claim)
                        self._conclusion_client.validate_spawn_conclusion_claim(
                            res["key"], conclusion_claim_token,
                        )
                        res = claimed
                    except DispatchError:
                        continue
                    prior_attempts, next_attempt_at = self._conclusion_retry_meta(res)
                    if next_attempt_at > now:
                        continue
                    if prior_attempts >= _CONCLUSION_MAX_ATTEMPTS:
                        try:
                            self._conclusion_client.record_spawn_conclusion(
                                res["key"],
                                detail=detail,
                                conclusion_state=_CONCLUSION_HELD,
                                conclusion_detail=res.get("conclusion_detail"),
                                claim_token=conclusion_claim_token,
                            )
                        except DispatchError:
                            pass
                        continue
                else:
                    if policy_applies:
                        local_sid = _parse_local_body_handle(res.get("session_handle"))
                    if policy_applies and local_sid is not None and preconcluded is None:
                        preconcluded = self._conclude_terminal_worker(res, task)
                        if (
                            preconcluded is not None
                            and self._conclusion_state(preconcluded) == _CONCLUSION_PENDING
                        ):
                            retry_key = f"conclusion:{res['key']}"
                            if now < self._resume_retry_after.get(retry_key, 0.0):
                                continue
                            prior_payload = self._conclusion_retry_payload(res)
                            if prior_payload.get("same_owner_nudge") == "delivered":
                                attempts = prior_attempts + 1
                                checkpoint = {
                                    **preconcluded,
                                    "attempts": attempts,
                                    "next_attempt_at": now
                                    + min(
                                        300,
                                        _CONCLUSION_RETRY_BASE_SECONDS
                                        * (2 ** max(0, attempts - 1)),
                                    ),
                                    "same_owner_nudge": "delivered",
                                }
                                state = (
                                    _CONCLUSION_HELD
                                    if attempts >= _CONCLUSION_MAX_ATTEMPTS
                                    else _CONCLUSION_PENDING
                                )
                                try:
                                    self._conclusion_client.record_spawn_conclusion(
                                        res["key"],
                                        conclusion_state=state,
                                        conclusion_detail=json.dumps(
                                            checkpoint,
                                            sort_keys=True,
                                            separators=(",", ":"),
                                        ),
                                    )
                                except DispatchError:
                                    pass
                                if exclusive:
                                    continue
                                preconcluded = checkpoint
                            elif (nudged := self._nudge_terminal_conclusion(res, task)) is None:
                                continue
                            elif not nudged:
                                attempts = prior_attempts + 1
                                conclusion_payload = {
                                    **preconcluded,
                                    "attempts": attempts,
                                    "next_attempt_at": now
                                    + min(
                                        300,
                                        _CONCLUSION_RETRY_BASE_SECONDS
                                        * (2 ** max(0, attempts - 1)),
                                    ),
                                    "same_owner_nudge": "unavailable",
                                }
                                state = (
                                    _CONCLUSION_HELD
                                    if attempts >= _CONCLUSION_MAX_ATTEMPTS
                                    else _CONCLUSION_PENDING
                                )
                                try:
                                    self._conclusion_client.record_spawn_conclusion(
                                        res["key"],
                                        conclusion_state=state,
                                        conclusion_detail=json.dumps(
                                            conclusion_payload,
                                            sort_keys=True,
                                            separators=(",", ":"),
                                        ),
                                    )
                                except DispatchError:
                                    pass
                                self._resume_retry_after[retry_key] = (
                                    now + _CONCLUSION_RETRY_BASE_SECONDS
                                )
                                continue
                            else:
                                self._resume_retry_after[retry_key] = (
                                    now + _CONCLUSION_RETRY_BASE_SECONDS
                                )
                                preconcluded = {
                                    **preconcluded,
                                    "attempts": prior_attempts + 1,
                                    "next_attempt_at": 0,
                                    "same_owner_nudge": "delivered",
                                }
                                try:
                                    res = self._conclusion_client.record_spawn_conclusion(
                                        res["key"],
                                        conclusion_state=_CONCLUSION_PENDING,
                                        conclusion_detail=json.dumps(
                                            preconcluded,
                                            sort_keys=True,
                                            separators=(",", ":"),
                                        ),
                                    )
                                except DispatchError:
                                    continue
                                self._resume_retry_after.pop(retry_key, None)
                                if exclusive:
                                    continue
                    try:
                        # Release the process slot before priming the worktree.
                        # A durable pending marker keeps transient liveness or
                        # command failures retryable after settlement.
                        self.client.settle_spawn(
                            res["key"],
                            detail=detail,
                            conclusion_state=(_CONCLUSION_PENDING if policy_applies else None),
                        )
                        settled += 1
                    except DispatchError:
                        continue
                if policy_applies and conclusion_claim_token is None:
                    try:
                        claim = self._conclusion_client.claim_spawn_conclusion_retry(res["key"])
                    except DispatchError:
                        log.exception(
                            "failed to claim terminal cleanup retry for %s",
                            res["key"],
                        )
                        continue
                    if not claim.get("claimed"):
                        continue
                    try:
                        conclusion_claim_token, claimed = self._validated_cleanup_claim(claim)
                        self._conclusion_client.validate_spawn_conclusion_claim(
                            res["key"],
                            conclusion_claim_token,
                        )
                        res = claimed
                        prior_attempts, _ = self._conclusion_retry_meta(res)
                    except DispatchError:
                        continue
                outcome = (
                    preconcluded
                    if preconcluded is not None
                    else self._conclude_terminal_worker(res, task)
                )
                if outcome is None:
                    continue
                final_detail = self._append_conclusion_detail(detail, outcome)
                conclusion_state = self._conclusion_state(outcome)
                conclusion_payload = dict(outcome)
                if conclusion_state == _CONCLUSION_PENDING:
                    attempts = prior_attempts + 1
                    next_attempt_at = now + min(300, _CONCLUSION_RETRY_BASE_SECONDS * (2 ** (attempts - 1)))
                    if attempts == 1 and "same_owner_nudge" not in conclusion_payload:
                        nudged = self._nudge_terminal_conclusion(res, task)
                        if nudged is None:
                            # Publish pending with the acquired token to finish this
                            # claim, without charging the unattempted resume.
                            attempts, next_attempt_at = self._conclusion_retry_meta(res)
                            conclusion_payload["same_owner_nudge"] = "policy-deferred"
                        else:
                            conclusion_payload["same_owner_nudge"] = "delivered" if nudged else "unavailable"
                    conclusion_payload.update(attempts=attempts, next_attempt_at=next_attempt_at)
                    if attempts >= _CONCLUSION_MAX_ATTEMPTS:
                        conclusion_state = _CONCLUSION_HELD
                try:
                    encoded_conclusion = json.dumps(
                        conclusion_payload,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                    if conclusion_claim_token is not None:
                        self._conclusion_client.record_spawn_conclusion(
                            res["key"],
                            conclusion_state=conclusion_state,
                            conclusion_detail=encoded_conclusion,
                            detail=final_detail,
                            claim_token=conclusion_claim_token,
                        )
                    else:
                        self.client.settle_spawn(
                            res["key"],
                            detail=final_detail,
                            conclusion_state=conclusion_state,
                            conclusion_detail=encoded_conclusion,
                        )
                except DispatchError:
                    log.exception(
                        "could not record terminal conclusion outcome for %s",
                        res["key"],
                    )
        return settled

    def hold_live_leases(self) -> int:
        """Heartbeat the lease of every **confirmed-alive** embodied worker.

        For each ``spawned`` reservation whose task is leased (``claimed``/
        ``started``), probe the embody session's liveness; when it is *confirmed
        alive*, send a lease heartbeat on the task's behalf. This keeps a
        live-but-quiet worker (one not emitting progress) from having its lease
        expire and being wrongly recovered/re-spawned -- the exact "don't trust
        the LLM to emit progress to hold its lease" gap.

        Safety: heartbeats fire **only** on a positive liveness result. A ``None``
        probe (dead *or* unreachable bridge) is never treated as alive *or* as
        proof-of-death here -- the lease simply rides its natural course, so a
        genuinely dead worker's lease still expires (its task is then held for
        recovery), and a transient bridge miss cannot mask a live worker (the
        worker's own activity still extends its lease). Returns the count held.
        """
        tracking = _tracking()
        local_by_id: dict[str, dict[str, Any]] | None = None
        held = 0
        from .activity_snapshots import capture
        snapshots = capture(self.client, self._pool_reservations(state=SpawnState.SPAWNED))
        for res, task in snapshots:
            if res.get("driver") == "restricted-bridge":
                from .supervisor_identity import publish_restricted_activity

                publish_restricted_activity(self, res, task)
                continue  # Its renewal hook heartbeats with the exact scoped incarnation.
            if task.get("status") == Status.SUSPENDED:
                continue
            owner = task.get("owner")
            # Headless fleet body: probe its agent-bridge session on the pool host;
            # heartbeat the origin lease only on a *confirmed-live* verdict, so a
            # live-but-quiet body (no progress between beats) doesn't have its lease
            # expire and get wrongly re-embodied. unknown/gone -> no heartbeat (the
            # lease rides its course; recover_gone handles a confirmed-gone body).
            fleet = _parse_fleet_body_handle(res.get("session_handle"))
            if fleet is not None:
                host, bridge_sid = fleet
                if self.publish_activity:
                    try:
                        fleet_activity = self.fleet_activity_fn(host, bridge_sid)
                    except Exception:  # best-effort observation, never fatal
                        fleet_activity = None
                    try:
                        self.client.set_activity(
                            task["id"],
                            fleet_activity,
                            reservation_key=res["key"],
                        )
                    except DispatchError:
                        pass
                if not owner:
                    continue
                try:
                    fverdict = self.fleet_verdict_fn(host, bridge_sid)
                except Exception:  # liveness is best-effort -- never fatal
                    fverdict = _tracking().UNKNOWN
                if fverdict == _tracking().LIVE and self.heartbeat:
                    try:
                        self.client.heartbeat(task["id"], owner)
                        held += 1
                    except DispatchError:
                        pass
                continue
            # Local headless body: probe its agent-bridge session on THIS host (no
            # SSH); heartbeat the lease only on a *confirmed-live* verdict, same as
            # the fleet path. unknown/gone -> no heartbeat (the lease rides its
            # course; recover_gone frees a confirmed-gone body).
            local_sid = _parse_local_body_handle(res.get("session_handle"))
            if local_sid is not None:
                if self.publish_activity:
                    if local_by_id is None:
                        local_observed_at = time.time()
                        local_by_id = {
                            str(row.get("session_id")): row
                            for row in tracking.list_local_body_sessions()
                            if isinstance(row, dict) and row.get("session_id")
                        }
                    try:
                        self.client.set_activity(
                            task["id"],
                            tracking.session_activity(local_by_id.get(local_sid)),
                            reservation_key=res["key"],
                            observed_at=local_observed_at,
                            admission_fence={k: task.get(k) for k in ("generation", "status", "started_at", "owner_session_id")},
                        )
                    except DispatchError:
                        pass
                if task.get("status") not in _LEASED:
                    continue
                if not owner:
                    continue
                try:
                    lverdict = self.local_body_verdict_fn(local_sid)
                except Exception:  # liveness is best-effort -- never fatal
                    lverdict = _tracking().UNKNOWN
                if lverdict == _tracking().LIVE and self.heartbeat:
                    try:
                        self.client.heartbeat(task["id"], owner)
                        held += 1
                    except DispatchError:
                        pass
                continue
            script_handle = _parse_script_body_handle(res.get("session_handle"))
            if script_handle is not None:
                _worker_id, pid, start_token, _task_file = script_handle
                if self.publish_activity:
                    try:
                        verdict = self.script_body_verdict_fn(pid, start_token)
                    except Exception:
                        verdict = _tracking().UNKNOWN
                    try:
                        self.client.set_activity(
                            task["id"],
                            "ACTIVE" if verdict == _tracking().LIVE else None,
                            reservation_key=res["key"],
                        )
                    except DispatchError:
                        pass
                if task.get("status") not in _LEASED or not owner:
                    continue
                try:
                    sverdict = self.script_body_verdict_fn(pid, start_token)
                except Exception:
                    sverdict = _tracking().UNKNOWN
                if sverdict == _tracking().LIVE and self.heartbeat:
                    try:
                        self.client.heartbeat(task["id"], owner)
                        held += 1
                    except DispatchError:
                        pass
                continue
            if task.get("status") not in _LEASED:
                if self.publish_activity:
                    try:
                        self.client.set_activity(task["id"], None, reservation_key=res["key"])
                    except DispatchError:
                        pass
                continue
            probe_worktree = _worktree_from_reservation(res, owner)
            if not probe_worktree or not owner:
                continue
            try:
                observed_at = time.time()
                session = self.liveness_fn(probe_worktree, _machine_from_owner(owner))
            except Exception:  # liveness is best-effort -- never let a probe be fatal
                session = None
            if not session:
                if self.publish_activity:
                    try:
                        self.client.set_activity(task["id"], None, reservation_key=res["key"],
                            observed_at=observed_at,
                            admission_fence={k: task.get(k) for k in ("generation", "status", "started_at", "owner_session_id")})
                    except DispatchError:
                        pass
                continue  # not confirmed alive -> let the lease ride
            if self.publish_activity:
                try:
                    self.client.set_activity(
                        task["id"],
                        tracking.session_activity(session),
                        reservation_key=res["key"],
                        observed_at=observed_at,
                        admission_fence={k: task.get(k) for k in ("generation", "status", "started_at", "owner_session_id")},
                    )
                except DispatchError:
                    pass
            try:
                if self.heartbeat:
                    self.client.heartbeat(task["id"], owner)
                    held += 1
            except DispatchError:
                pass
        return held

    def renew_restricted_grants(self) -> int:
        from .supervisor_identity import renew_restricted_grants

        return renew_restricted_grants(self)

    def recover_gone(self) -> int:
        """Release the spawn reservation of a **confirmed-gone** embody so its
        task can be re-embodied -- the auto-recovery half of the liveness model.

        For each ``spawned`` reservation, resolve the embodied session's liveness
        to the tri-state verdict (identity-keyed on the task's captured
        ``owner_session_id``) and act **only on a confirmed** result:

        - ``gone``    -> the embody is provably absent (its worktree is empty, or a
          different session reused it). Release the reservation (``fail_spawn``) so
          the next :meth:`poll_once` can re-reserve and re-embody; the replacement
          resumes from the task's ``progress_log``. A still-leased task is first
          **requeued on the gone owner's behalf** (an on-behalf ``yield_task``,
          across worktree, fleet, and local bodies alike) so re-embody is prompt
          rather than waiting out the lease -- the coordinator's own lease-expiry
          GC is only the backstop. A task whose embody died *before* it claimed is
          already queued.
        - ``live``    -> leave it (:meth:`hold_live_leases` heartbeats it).
        - ``unknown`` -> leave it. A still-starting-up worker, or an unreachable
          bridge, is **never** treated as death -- recovery never fires on
          ignorance (the safety guarantee behind liveness-not-lease).

        Ordinary and restricted Bridge conversations retain their reservation
        even when their process stops; an explicit lifecycle operation, not
        process liveness, governs retirement.

        A terminal task is settled by :meth:`reconcile`; a dead-lettered one is
        settled here (held, not re-spawned). A body that posted a card/progress
        beat after its reservation is also settled: its turn succeeded, so its
        normal exit must not consume the failed-*spawn* budget. An unproductive
        disappearance uses ``fail_spawn`` and still counts toward dead-lettering.
        Returns the count recovered.
        """
        from . import tracking

        recovered = 0
        for res in self._pool_reservations(state=SpawnState.SPAWNED):
            if res.get("driver") in {"ordinary-bridge", "restricted-bridge"}:
                continue  # A stopped native process does not retire its retained conversation.
            try:
                task = self.client.get(res["task_id"])
            except DispatchError:
                continue  # task vanished; leave the reservation for a human
            status = task.get("status")
            from .supervisor_pool_startup import supervise_pool_startup

            if supervise_pool_startup(self, res, task, observe_only=True) is not None:
                continue
            if status in _TERMINAL:
                continue  # reconcile() settles provably-finished tasks
            if status == Status.SUSPENDED:
                continue  # dormant ownership is intentional, not a gone body
            owner = task.get("owner")
            # Headless fleet body: no worktree handle, but its recovery handle is
            # the pool host's agent-bridge session -- probe THAT for liveness and
            # release a *confirmed-gone* body so poll_once re-embodies it (the
            # replacement resumes from the task's progress_log). Same tri-state
            # safety as the worktree path: only GONE releases; live/unknown never.
            fleet = _parse_fleet_body_handle(res.get("session_handle"))
            if fleet is not None:
                host, bridge_sid = fleet
                try:
                    fverdict = self.fleet_verdict_fn(host, bridge_sid)
                except Exception:  # liveness is best-effort -- never fatal
                    fverdict = tracking.UNKNOWN
                if fverdict == tracking.GONE:
                    # Requeue the task if the dead body still holds its lease --
                    # yield on its behalf (preserving goal + progress_log) so
                    # re-embody is PROMPT instead of waiting out the 15-min lease
                    # (the origin can't liveness-probe a synthetic owner, so its
                    # own GC would only requeue on expiry). Then release the
                    # reservation so poll_once re-embodies from the recorded
                    # progress. A queued task (body died before claiming) needs no
                    # yield -- just the release.
                    if status in _LEASED and owner:
                        try:
                            self.client.yield_task(
                                task["id"],
                                owner,
                                note="fleet body confirmed gone; requeued for re-embody",
                                release_spawn=False,
                            )
                        except DispatchError:
                            pass  # lease-expiry GC is the backstop requeue
                    try:
                        detail = f"fleet body confirmed gone ({host}:{bridge_sid})"
                        productive = _reservation_made_progress(res, task)
                        if res.get("worktree_ownership") == "created":
                            self.client.request_spawn_release(
                                res["key"],
                                detail=(
                                    f"{detail}; productive turn completed"
                                    if productive
                                    else detail
                                ),
                                disposition="settled" if productive else "failed",
                            )
                        elif productive:
                            self.client.settle_spawn(
                                res["key"],
                                detail=f"{detail}; productive turn completed",
                                release_requested=True,
                            )
                        else:
                            self.client.fail_spawn(
                                res["key"], detail=detail, release_requested=True
                            )
                        recovered += 1
                        log.info(
                            "recovered gone fleet body for task %s (%s); reservation "
                            "released for re-embody",
                            task["id"],
                            res["key"],
                        )
                    except DispatchError:
                        log.exception("recovery release failed for reservation %s", res["key"])
                continue  # fleet body handled -> don't fall to the worktree path
            # Local headless body: no worktree handle either, but its recovery
            # handle is THIS host's agent-bridge session -- probe it locally (no
            # SSH) and release a *confirmed-gone* body so poll_once re-embodies it.
            # This is the fix for the orphaned-reservation slot-starve: an
            # ended/cancelled local headless body (e.g. `agent-bridge end
            # <session>` after a run cancel) is now settled automatically instead
            # of holding the label's concurrency slot forever. Same tri-state
            # safety: only GONE releases; live/unknown never.
            local_sid = _parse_local_body_handle(res.get("session_handle"))
            if local_sid is not None:
                try:
                    lverdict = self.local_body_verdict_fn(local_sid)
                except Exception:  # liveness is best-effort -- never fatal
                    lverdict = tracking.UNKNOWN
                if lverdict == tracking.GONE:
                    # Requeue the task if the dead body still holds its lease
                    # (yield on its behalf, preserving goal + progress_log) so
                    # re-embody is prompt, then release the reservation. A queued
                    # task (body died before claiming) needs no yield.
                    if status in _LEASED and owner:
                        try:
                            self.client.yield_task(
                                task["id"],
                                owner,
                                note="local body confirmed gone; requeued for re-embody",
                                release_spawn=False,
                            )
                        except DispatchError:
                            pass  # lease-expiry GC is the backstop requeue
                    try:
                        detail = f"local body confirmed gone ({local_sid})"
                        productive = _reservation_made_progress(res, task)
                        if res.get("worktree_ownership") == "created":
                            self.client.request_spawn_release(
                                res["key"],
                                detail=(
                                    f"{detail}; productive turn completed"
                                    if productive
                                    else detail
                                ),
                                disposition="settled" if productive else "failed",
                            )
                        elif productive:
                            self.client.settle_spawn(
                                res["key"],
                                detail=f"{detail}; productive turn completed",
                                release_requested=True,
                            )
                        else:
                            self.client.fail_spawn(
                                res["key"], detail=detail, release_requested=True
                            )
                        recovered += 1
                        log.info(
                            "recovered gone local body for task %s (%s); reservation "
                            "released for re-embody",
                            task["id"],
                            res["key"],
                        )
                    except DispatchError:
                        log.exception("recovery release failed for reservation %s", res["key"])
                continue  # local body handled -> don't fall to the worktree path
            script_handle = _parse_script_body_handle(res.get("session_handle"))
            if script_handle is not None:
                worker_id, pid, start_token, task_file = script_handle
                try:
                    sverdict = self.script_body_verdict_fn(pid, start_token)
                except Exception:
                    sverdict = tracking.UNKNOWN
                if sverdict == tracking.GONE:
                    if status == Status.QUEUED and not owner:
                        from .action_controls import action_inhibited

                        if (
                            res.get("startup_complete") is not True
                            or action_inhibited("worker-admission", logger=log)
                        ):
                            continue
                        try:
                            self.client.fail_spawn(
                                res["key"],
                                detail="script body exited before acquiring the task",
                                release_requested=True,
                            )
                            _cleanup_script_task_file(task_file)
                            recovered += 1
                        except DispatchError:
                            log.exception("failed to release unclaimed script startup %s", res["key"])
                        continue
                    _cleanup_script_task_file(task_file)
                    detail = (
                        "script body exited without explicit complete/abandon "
                        f"(worker {worker_id}, pid {pid})"
                    )
                    try:
                        self.client.abandon(
                            task["id"],
                            worker_id=worker_id,
                            permitted=True,
                            reason=detail,
                            expected_generation=task.get("generation"),
                            expected_owner_session_id=task.get("owner_session_id"),
                        )
                    except DispatchError:
                        log.exception("failed to abandon gone script task %s", task["id"])
                    try:
                        self.client.settle_spawn(
                            res["key"], detail=detail, release_requested=True
                        )
                        recovered += 1
                        log.info(
                            "abandoned gone script body for task %s (%s)",
                            task["id"],
                            res["key"],
                        )
                    except DispatchError:
                        log.exception("failed to settle gone script reservation %s", res["key"])
                continue
            worktree = _worktree_from_reservation(res, owner)
            if not worktree:
                continue  # headless / no worktree handle -> not recoverable here
            try:
                verdict = self.verdict_fn(
                    worktree, _machine_from_owner(owner), task.get("owner_session_id")
                )
            except Exception:  # liveness is best-effort -- never let a probe be fatal
                verdict = tracking.UNKNOWN
            if verdict != tracking.GONE:
                continue  # live or unknown -> never recover on ignorance
            try:
                # Requeue the task if the gone owner still holds its lease -- yield
                # on its behalf (preserving goal + progress_log) so re-embody is
                # PROMPT instead of waiting out the lease. This matches the fleet/
                # local body paths above; without it a confirmed-gone worktree
                # owner's task lingers LEASED (not spawn-eligible) until the
                # coordinator's lease-expiry GC requeues it -- a lease-window where
                # the replacement is needlessly delayed (the liveness-not-lease
                # gap). A queued task (embody died before claiming) needs no yield.
                if status in _LEASED and owner:
                    try:
                        self.client.yield_task(
                            task["id"],
                            owner,
                            note="worktree owner confirmed gone; requeued for re-embody",
                            release_spawn=False,
                        )
                    except DispatchError:
                        pass  # lease-expiry GC is the backstop requeue
                detail = f"owner confirmed gone ({worktree})"
                productive = _reservation_made_progress(res, task)
                if res.get("worktree_ownership") == "created":
                    self.client.request_spawn_release(
                        res["key"],
                        detail=(f"{detail}; productive turn completed" if productive else detail),
                        disposition="settled" if productive else "failed",
                    )
                elif productive:
                    self.client.settle_spawn(
                        res["key"],
                        detail=f"{detail}; productive turn completed",
                        release_requested=True,
                    )
                else:
                    self.client.fail_spawn(res["key"], detail=detail, release_requested=True)
                recovered += 1
                log.info(
                    "recovered gone embody for task %s (%s); reservation released for re-embody",
                    task["id"],
                    res["key"],
                )
            except DispatchError:
                log.exception("recovery release failed for reservation %s", res["key"])
        return recovered

    def redrive_unclaimed_spawns(self, *, now: float | None = None) -> int:
        """Prompt live embodied workers that exist but never claimed the task.

        A supervisor/bridge restart can leave a reservation in ``spawned`` while
        the task is still ``queued`` and unowned: the body exists, but its seed
        was lost or never resumed. That reservation must remain active (to
        prevent duplicate spawns), but the live worker needs one explicit drive
        prompt so it can claim/start/complete the task. CLI sessions require
        confirmed liveness. An ordinary native continuation requires retained
        identity and clear custody; Bridge owns same-native stopped recovery.
        """
        from .action_controls import action_inhibited
        from .admission_holds import supervisor_inhibited

        redriven = 0
        for res in self._pool_reservations(state=SpawnState.SPAWNED):
            key = res.get("key")
            if not key or key in self._redriven_spawn_keys:
                continue
            candidate: dict[str, Any] | None = None
            if res.get("driver") in {"cli", "ordinary-bridge"}:
                try:
                    candidate = self.client.get(res["task_id"])
                except DispatchError:
                    continue
                from .supervisor_pool_startup import supervise_pool_startup

                startup = supervise_pool_startup(self, res, candidate, now=now)
                if startup is not None:
                    redriven += int(startup)
                    continue
            if res.get("startup_complete") is not True and res.get("driver") != "ordinary-bridge":
                continue
            if res.get("release_requested"):
                continue
            if res.get("driver") == "ordinary-bridge":
                try:
                    current = self.client.get_reservation(key)
                    session = current.get("ordinary_redrive")
                    if not isinstance(session, dict) or (
                        type(session.get("version")) is not int or session["version"] != 2
                    ):
                        log.info(
                            "native redrive held for %s: %s", key,
                            current.get("ordinary_redrive_error") or "unsupported coordinator redrive facts",
                        )
                        continue
                    task = self.client.get(res["task_id"])
                    if task.get("status") != Status.QUEUED or task.get("owner") or (
                        task.get("generation") != session.get("task_generation")
                    ) or task.get("hold_reason") is not None or task.get("awaiting_steer"):
                        continue
                    from .ordinary_native_redrive import drive_or_observe
                    held = action_inhibited("worker-admission", logger=log) or supervisor_inhibited(self, task, current)
                    if drive_or_observe(self, current, task, session, held=held):
                        self._redriven_spawn_keys.add(key)
                        redriven += 1
                except (DispatchError, ValueError, KeyError, RuntimeError):
                    log.exception("retained native redrive refused for %s", key)
                continue
            if _parse_fleet_body_handle(res.get("session_handle")) is not None:
                continue
            if _parse_local_body_handle(res.get("session_handle")) is not None:
                continue
            if _parse_script_body_handle(res.get("session_handle")) is not None:
                continue
            try:
                task = candidate if candidate is not None else self.client.get(res["task_id"])
            except DispatchError:
                continue
            if task.get("status") != Status.QUEUED or task.get("owner"):
                continue
            worktree = _worktree_from_reservation(res, task.get("owner"))
            if not worktree:
                continue
            machine = _machine_from_owner(task.get("owner"))
            try:
                session = self.liveness_fn(worktree, machine)
            except Exception:
                session = None
            if not session:
                continue
            if action_inhibited("worker-admission", logger=log):
                break
            if supervisor_inhibited(self, task, res):
                continue
            try:
                pending = self.client.record_spawn(
                    key,
                    session_handle=session.get("session_id"),
                    worktree=session.get("worktree_id") or worktree,
                    startup_complete=False,
                    startup_revision=res.get("startup_revision"),
                )
            except DispatchError:
                log.exception("could not fence redrive startup for %s", key)
                continue
            try:
                if self.redrive_fn(worktree, machine, task, session, res):
                    self.client.record_spawn(
                        key, session_handle=session.get("session_id"),
                        worktree=session.get("worktree_id") or worktree,
                        startup_complete=True,
                        startup_revision=pending.get("startup_revision"),
                    )
                    self._redriven_spawn_keys.add(key)
                    redriven += 1
                    if self.publish_activity:
                        try:
                            self.client.set_activity(task["id"], "ACTIVE", reservation_key=key)
                        except DispatchError:
                            pass
                    log.info(
                        "re-drove live unclaimed embody for task %s (%s)",
                        task["id"],
                        key,
                    )
            except Exception:
                log.exception("redrive failed for reservation %s", key)
        return redriven

    def nudge_stalled(self, *, now: float | None = None) -> int:
        """Nudge a worker that is **confirmed alive but has gone quiet** -- no
        progress within ``stall_seconds`` (*nudge-before-recover*).

        A nudge is an attributed, non-blocking steering message; it is **not**
        recovery (that is gated on a *gone* verdict, :meth:`recover_gone`). Only a
        **confirmed-alive** worker is nudged (a ``None`` liveness result is left to
        recovery, never nudged into the void), and at most **once per stall window**
        per task -- so a slow-but-live worker is prodded, never spammed, and elapsed
        quiet never escalates past a prod on its own. Returns the count nudged.
        """
        if not self.stall_seconds:
            return 0
        now = time.time() if now is None else now
        nudged = 0
        for res in self._pool_reservations(state=SpawnState.SPAWNED):
            try:
                task = self.client.get(res["task_id"])
            except DispatchError:
                continue
            if task.get("status") not in _LEASED:
                continue  # only a worker actively holding the task can be stalled
            last = task.get("last_seen_at") or task.get("started_at") or 0
            if (now - last) < self.stall_seconds:
                continue  # recently active -> not stalled
            if (now - self._last_nudge.get(task["id"], 0.0)) < self.stall_seconds:
                continue  # cooldown -> already nudged this window
            owner = task.get("owner")
            worktree = _worktree_from_reservation(res, owner)
            if not worktree:
                continue
            machine = _machine_from_owner(owner)
            try:
                alive = self.liveness_fn(worktree, machine)
            except Exception:  # liveness is best-effort -- never let a probe be fatal
                alive = None
            if not alive:
                continue  # not confirmed alive -> recovery's job, not a nudge
            try:
                if self.nudge_fn(worktree, machine, task):
                    self._last_nudge[task["id"]] = now
                    nudged += 1
                    log.info(
                        "nudged stalled-but-live worker for task %s (%s)",
                        task["id"],
                        worktree,
                    )
            except Exception:  # a failed nudge is never fatal
                log.exception("nudge failed for task %s", task["id"])
        return nudged

    # -- retired reactive wait compatibility seam -----------------------------

    def wait_for_turn_end(
        self,
        timeout: float,
        *,
        sleep: Callable[[float], None] | None = None,
    ) -> bool:
        """Wait for one coalesced push wake or the ordinary interval."""
        sleep = sleep or time.sleep
        if timeout < 0:
            raise ValueError("supervisor interval must be non-negative")
        if self.event_wake is not None:
            from .config import run_dir as _run_dir
            from .supervisor_retire_signal import is_retire_requested

            if timeout <= 1.0:
                if is_retire_requested(_run_dir()):
                    raise KeyboardInterrupt("supervisor retirement requested")
                return self.event_wake.wait(timeout)
            remaining = timeout
            while remaining > 0:
                if is_retire_requested(_run_dir()):
                    raise KeyboardInterrupt("supervisor retirement requested")
                step = min(1.0, remaining)
                if self.event_wake.wait(step):
                    return True
                remaining -= step
            return False
        if sleep is time.sleep and timeout > 1.0:
            from .config import run_dir as _run_dir
            from .supervisor_retire_signal import is_retire_requested

            remaining = timeout
            while remaining > 0:
                if is_retire_requested(_run_dir()):
                    raise KeyboardInterrupt("supervisor retirement requested")
                step = min(1.0, remaining)
                sleep(step)
                remaining -= step
            return False
        sleep(timeout)
        return False

    def _sync_event_subscriptions(self) -> None:
        if self.event_wake is None:
            return
        subscriptions: list[BridgeSubscription] = []
        for reservation in self._pool_reservations(state=SpawnState.SPAWNED):
            fleet = _parse_fleet_body_handle(reservation.get("session_handle"))
            if fleet is None:
                continue
            host, session_id = fleet
            subscriptions.append(
                BridgeSubscription(
                    host=host,
                    session_id=session_id,
                    caller_id=self._event_caller_id,
                )
            )
        self.event_wake.update(subscriptions)

    def _effective_max_attempts(self, task: dict[str, Any]) -> int:
        """The dead-letter bound for ``task``: the most-permissive per-label
        override across its labels, else the global ``max_attempts`` (0 = no
        bound)."""
        overrides = [
            self.label_max_attempts[label]
            for label in (task.get("labels") or [])
            if label in self.label_max_attempts
        ]
        return max(overrides) if overrides else self.max_attempts

    def advance_via_evaluator(self) -> int:
        """Feed each newly-concluded task's lifecycle event to the evaluator and
        apply its decisions (the service-driven loop-advancement pass).

        Lists recent concluded tasks in the lane (submitted / abandoned), and for
        each one not yet seen this process, synthesizes the coordinator-shaped
        lifecycle event ``{"type": "task.submitted"|"task.abandoned", "task":
        {...}}``, runs the evaluator, and applies the returned decisions through
        :func:`~agent_dispatch.producers.evaluator.apply_decisions` (an ``Emit``
        creates a follow-up task in this lane). Returns the number of follow-up
        tasks emitted.

        Best-effort and non-fatal: a bad evaluator or a failed create is logged
        and skipped, never allowed to abort the supervision cycle. Each task's
        concluded event fires **at most once per process**; the emitted follow-up's
        ``dedup_key`` is the durable cross-restart guard against duplicates.
        """
        if self.evaluator is None:
            return 0
        from .producers.evaluator import apply_decisions

        try:
            terminal = self.client.list(
                repo=self.repo,
                status=[Status.SUBMITTED, Status.COMPLETED, Status.ABANDONED],
                evaluator_ref=self.evaluator_ref or "",
                limit=self.evaluate_limit,
            )
        except DispatchError:
            log.exception("evaluator pass: listing terminal tasks failed")
            return 0

        emitted = 0
        for task in terminal:
            tid = task.get("id")
            if not tid or tid in self._evaluated:
                continue
            # Query-side filtering keeps the result limit fair on upgraded
            # coordinators; this defensive check preserves isolation when a
            # version-skewed coordinator ignores the new query parameter.
            if task.get("evaluator_ref") != self.evaluator_ref:
                continue
            self._evaluated.add(tid)  # fire once per process, success or not
            status = task.get("status")
            if status == Status.SUBMITTED and task.get("require_verification"):
                continue
            event_type = "task.abandoned" if status == Status.ABANDONED else "task.submitted"
            event_task = dict(task)
            if status == Status.COMPLETED and not task.get("require_verification"):
                event_task["status"] = Status.SUBMITTED
            event = {"type": event_type, "task": event_task}
            try:
                decisions = self.evaluator.evaluate(event)
                results = apply_decisions(
                    decisions,
                    creator=self.client.create,
                    repo=self.repo,
                    task_id=tid,
                    confirmer=self.client.confirm,
                    abandoner=lambda task_id, **kwargs: self.client.abandon(
                        task_id,
                        worker_id=kwargs.get("actor"),
                        permitted=True,
                        reason=kwargs.get("reason"),
                        expected_status=Status.SUBMITTED,
                    ),
                )
            except Exception:  # a domain evaluator/create must never crash the loop
                log.exception("evaluator pass: advancing task %s failed", tid)
                continue
            for r in results:
                if r.get("decision") == "emit" and r.get("created"):
                    emitted += 1
                    log.info(
                        "evaluator pass: task %s (%s) -> emitted follow-up %s",
                        tid,
                        event["type"],
                        r["created"].get("id"),
                    )
                elif r.get("decision") == "confirm" and r.get("completed"):
                    log.info(
                        "evaluator pass: task %s (%s) -> completed",
                        tid,
                        event["type"],
                    )
        # Bound the in-process guard so a long-lived supervisor doesn't grow it
        # without limit -- keep the most recent terminal ids (dedup_key still
        # guards anything evicted).
        if len(self._evaluated) > 4 * self.evaluate_limit:
            keep = {str(t["id"]) for t in terminal if t.get("id")}
            self._evaluated = keep
        return emitted

    def _failed_spawn_counts(self) -> dict[str, int] | None:
        """Count FAILED spawn reservations per task id (the dead-letter signal).

        Returns ``None`` (not ``{}``) when the coordinator can't be reached,
        so ``poll_once`` can fail closed -- block new spawns this cycle --
        instead of assuming zero failures for every task, which could let one
        that has already exhausted ``max_attempts`` keep retrying past its
        bound during an outage.
        """
        try:
            reservations = self._pool_reservations(state=SpawnState.FAILED, strict=True)
        except _ReservationsUnavailable:
            return None
        counts: dict[str, int] = {}
        for res in reservations:
            counts[res["task_id"]] = counts.get(res["task_id"], 0) + 1
        return counts

    def _is_dead_lettered(self, task: dict[str, Any], failed_counts: dict[str, int]) -> bool:
        """Whether ``task`` has exhausted its (possibly per-label) spawn-attempt
        bound and should no longer be auto-retried.

        Held, not lost: the failed reservation history stays queryable
        (``reservations list --state failed``) and an operator can intervene.
        A bound of 0 (global or per-label) disables dead-lettering for the task.
        """
        cap = self._effective_max_attempts(task)
        if not cap:
            return False
        return failed_counts.get(task["id"], 0) >= cap

    def _log_dead_lettered(self, tasks: Sequence[dict[str, Any]], failed_counts: dict[str, int]) -> set[str]:
        blocked = [
            (
                task["id"],
                failed_counts.get(task["id"], 0),
                self._effective_max_attempts(task),
            )
            for task in tasks
            if self._is_dead_lettered(task, failed_counts)
        ]
        signature = tuple(sorted(blocked))
        if signature != self._dead_letter_signature:
            self._dead_letter_signature = signature
            if signature:
                shown = ", ".join(
                    f"{task_id} ({failures}/{cap})" for task_id, failures, cap in signature[:10]
                )
                suppressed = f"; +{len(signature) - 10} more" if len(signature) > 10 else ""
                log.warning(
                    "%d spawn-dead-lettered task(s): %s%s; inspect with "
                    "`agent-dispatch reservations list --state failed`; rearm one "
                    "with `agent-dispatch reservations rearm <task> --permit "
                    "--reason <reason>`",
                    len(signature),
                    shown,
                    suppressed,
                )
        return {task_id for task_id, _failures, _cap in signature}

    def poll_once(self, *, now: float | None = None) -> list[str]:
        """One supervision cycle: reconcile, hold live leases, then spawn eligible
        tasks up to the cap.

        Returns the ids of tasks spawned this cycle.
        """
        from .supervisor_cycle import poll_once

        return poll_once(self, now=now)

    def serve(
        self,
        *,
        interval: float = 30.0,
        on_cycle: Callable[[list[str]], None] | None = None,
        on_cycle_start: Callable[[], None] | None = None,
        on_cycle_failure: Callable[[], None] | None = None,
    ) -> None:
        """Run :meth:`poll_once` each cycle, waiting between cycles.

        Push delivery changes latency only; the timeout always preserves ordinary
        fixed-interval reconciliation as the correctness floor. ``on_cycle_failure``
        publishes a cycle that ended before completion.
        """
        from .config import run_dir as _run_dir
        from .diagnostic_logs import maintain_file_logging
        from .supervisor_retire_signal import clear_retire_request, is_retire_requested

        with admit_daemon_instance(
            "agent-dispatch-lane", source=__file__, purpose="production",
        ):
            event_wake = self.event_wake
            try:
                while True:
                    if is_retire_requested(_run_dir()):
                        clear_retire_request(_run_dir())
                        return
                    maintain_file_logging()
                    boundary = self._recheck_governance("iteration-boundary")
                    if boundary is not None and boundary.get("status") != "ready":
                        log.warning(
                            "supervisor backing off at %s: %s (%s)",
                            boundary.get("checkpoint"),
                            boundary.get("reason"),
                            boundary.get("status"),
                        )
                        try:
                            self.wait_for_turn_end(_GOVERNANCE_BACKOFF_SECONDS)
                        except KeyboardInterrupt:
                            return
                        continue
                    try:
                        cycle_started = True
                        cycle_finished = False
                        if on_cycle_start is not None:
                            on_cycle_start()
                        spawned = self.poll_once()
                        if on_cycle is not None:
                            from .spawn_diagnostics import SpawnDiagnostics

                            with SpawnDiagnostics(supervisor_id=self.supervisor_id).stage("on_cycle"):
                                on_cycle(spawned)
                        cycle_finished = True
                    except KeyboardInterrupt:
                        return
                    except Exception as exc:
                        if on_cycle_failure is not None and cycle_started and not cycle_finished:
                            try:
                                on_cycle_failure()
                            except Exception as failure_error:
                                log.error(
                                    "supervision cycle failure status could not be published (%s)",
                                    type(failure_error).__name__,
                                )
                        # The causal stage already recorded the filtered error. Rendering
                        # its traceback here would reintroduce credentials and prompts.
                        log.error("supervision cycle failed (%s); inspect spawn stage records",
                                  type(exc).__name__)
                    try:
                        self.wait_for_turn_end(interval)
                    except KeyboardInterrupt:
                        return
            finally:
                if self.placement_audit is not None:
                    self.placement_audit.close()
                if event_wake is not None:
                    event_wake.close_and_wait()
