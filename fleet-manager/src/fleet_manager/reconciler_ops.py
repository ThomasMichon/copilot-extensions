"""Preflight resolution, monotonic release-floor checks, and cutover recovery helpers."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import Any

from .node_journal import NodeJournal
from .reconciler_approvals import (
    CONFIG_MOUNTS,
    PreflightServicePlan,
    candidate_workload_id,
    fallback_stack_id,
    preflight_service,
    topological_service_order,
    vault_grants_for_service,
)
from .reconciler_deletion import (
    execute_predecessor_drain_cutoff,
    process_pending_retirements,
    reconcile_deletion,
    verify_serving_ownership_for_retirement,
)
from .reconciler_journal import (
    RecoveryOutcome,
    physical_resource_id,
    recover_prior_operation,
    recover_staged_candidate_checkpoint,
)
from .reconciler_models import (
    CutoverCheckpoint,
    GatewayRouteAdapter,
    HostProbeAdapter,
    KomodoConvergeError,
    KomodoConvergenceAdapter,
    KomodoTimeoutError,
    LastKnownGood,
    LiveGatewayRouteState,
    PendingRetirement,
    ReconcileState,
    ServiceReconcileOutcome,
    advance_release_floor,
    advance_release_floor_from_checkpoint,
    check_release_floor,
)
from .reconciler_staging import (
    build_converge_bundle,
    cleanup_candidate_route_for_checkpoint,
    resolve_candidate_route_id_for_cleanup,
)
from .suite_release import VerifiedSuiteRelease

__all__ = [
    "CONFIG_MOUNTS",
    "PreflightServicePlan",
    "advance_release_floor",
    "advance_release_floor_from_checkpoint",
    "build_converge_bundle",
    "check_release_floor",
    "classify_host_states",
    "complete_cutover_from_checkpoint",
    "next_candidate_identity",
    "preflight_service",
    "process_pending_retirements",
    "reconcile_deletion",
    "recover_cross_machine_checkpoint",
    "recover_pending_activations",
    "recover_staged_candidate_checkpoint",
    "recover_uncertain_promotion",
    "resolve_stale_checkpoint",
    "route_matches_checkpoint",
    "teardown_failed_candidate",
    "topological_service_order",
    "vault_grants_for_service",
    "verify_and_cutover",
]


def classify_host_states(
    *,
    compiled_candidate: Mapping[str, Any],
    compiled_previous: Mapping[str, Any] | None,
    state: ReconcileState,
    host_probe: HostProbeAdapter,
) -> dict[str, str]:
    """Classify reachability for every declared or observed machine (unreachable -> unknown)."""
    all_machines: set[str] = set(compiled_candidate["machines"])
    if compiled_previous is not None:
        all_machines.update(compiled_previous["machines"])
    for lkg in state.last_known_good.values():
        all_machines.add(lkg.machine)
    for cp in state.active_cutovers.values():
        all_machines.add(cp.machine)
        if cp.predecessor_machine:
            all_machines.add(cp.predecessor_machine)
    for pending in state.pending_retirements:
        all_machines.add(pending.machine)
    return {
        machine: ("reachable" if host_probe.is_reachable(machine) else "unknown")
        for machine in sorted(all_machines)
    }


def next_candidate_identity(
    service_name: str,
    *,
    next_gen: int,
    prior_lkg: LastKnownGood | None,
) -> tuple[str, str]:
    """Allocate a distinct candidate workload identity + blue/green slot never colliding with serving."""
    if prior_lkg is not None and prior_lkg.workload_id.endswith("-slot-a"):
        slot_label = "slot-b"
    elif prior_lkg is not None and prior_lkg.workload_id.endswith("-slot-b"):
        slot_label = "slot-a"
    else:
        slot_label = "slot-a" if next_gen % 2 == 1 else "slot-b"
    return candidate_workload_id(service_name, generation=next_gen, slot_label=slot_label), slot_label


def route_matches_checkpoint(route: LiveGatewayRouteState, cp: CutoverCheckpoint) -> bool:
    """Return True if an authoritative Gateway serving route already serves this checkpoint."""
    if not route.readback_authoritative or not route.exists:
        return False
    if route.slot is not None and route.slot != cp.slot:
        return False
    if route.path_prefix is not None and route.path_prefix != cp.path_prefix:
        return False
    if (
        cp.external_exposure is not None
        and route.external_exposure is not None
        and dict(route.external_exposure) != dict(cp.external_exposure)
    ):
        return False
    if route.workload_id is not None and route.workload_id != cp.candidate_workload_id:
        return False
    if route.generation is not None and route.generation != cp.generation:
        return False
    return bool(
        (route.workload_id is not None and route.workload_id == cp.candidate_workload_id)
        or (route.generation is not None and route.generation == cp.generation)
        or (cp.serving_route_id is not None and route.serving_route_id == cp.serving_route_id)
    )


def recover_pending_activations(
    *,
    state: ReconcileState,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
    host_states: Mapping[str, str],
    persist_state: Callable[[], None],
    invalidate_cache: Callable[[str], None],
    preflight_plans: Mapping[str, PreflightServicePlan],
    verified_release: VerifiedSuiteRelease,
    source_revision: str,
    rollback_approval: Mapping[str, object] | None,
    trusted_approver_keys: Mapping[str, str | bytes],
    approved_rollback: bool,
) -> tuple[bool, dict[str, ServiceReconcileOutcome]]:
    """Recover ALL pending post-verification activations and re-check floor before any mutation."""
    pre_recovered: dict[str, ServiceReconcileOutcome] = {}
    for svc_name in sorted(state.active_cutovers):
        cp = state.active_cutovers.get(svc_name)
        if cp is None:
            continue
        if cp.phase in ("flipped_serving", "drained_predecessor"):
            if advance_release_floor_from_checkpoint(
                state,
                cp,
                verified_release=verified_release,
                approved_rollback=approved_rollback,
            ):
                persist_state()
            continue
        if cp.phase != "verified_candidate" or cp.teardown_pending:
            continue
        try:
            route = gateway.inspect_serving_route(
                cp.service_name,
                slot=cp.slot,
                path_prefix=cp.path_prefix,
            )
        except (KomodoTimeoutError, TimeoutError):
            route = LiveGatewayRouteState(exists=False, readback_authoritative=False)
        if not route.readback_authoritative:
            probe_state = ReconcileState(release_floor=state.release_floor)
            if advance_release_floor_from_checkpoint(
                probe_state,
                cp,
                verified_release=verified_release,
                approved_rollback=approved_rollback,
            ):
                check_release_floor(
                    probe_state,
                    verified_release,
                    source_revision=source_revision,
                    rollback_approval=rollback_approval,
                    trusted_approver_keys=trusted_approver_keys,
                )
            pre_recovered[svc_name] = ServiceReconcileOutcome(
                service_name=cp.service_name,
                machine=cp.machine,
                action="converge",
                status="recovery_pending",
                generation=cp.generation,
                image=cp.image,
                workload_id=cp.candidate_workload_id,
                candidate_route_id=cp.candidate_route_id,
                resumed_from_phase=cp.phase,
                reason="inconclusive-serving-route-readback",
            )
            continue
        if not route_matches_checkpoint(route, cp):
            continue
        promoted_cp = CutoverCheckpoint(
            **{
                **cp.as_dict(),
                "phase": "flipped_serving",
                "serving_route_id": route.serving_route_id or cp.serving_route_id,
            }
        )
        state.active_cutovers[svc_name] = promoted_cp
        advance_release_floor_from_checkpoint(
            state,
            promoted_cp,
            verified_release=verified_release,
            approved_rollback=approved_rollback,
        )
        persist_state()
        invalidate_cache(svc_name)
        outcome = complete_cutover_from_checkpoint(
            promoted_cp,
            state=state,
            gateway=gateway,
            komodo=komodo,
            host_states=host_states,
            persist_state=persist_state,
            verified_release=verified_release,
            approved_rollback=approved_rollback,
            resumed_from_phase="verified_candidate",
        )
        desired_plan = preflight_plans.get(svc_name)
        if outcome.status != "converged" or (
            desired_plan is not None and cp.desired_digest == desired_plan.desired_digest
        ):
            pre_recovered[svc_name] = outcome

    if check_release_floor(
        state,
        verified_release,
        source_revision=source_revision,
        rollback_approval=rollback_approval,
        trusted_approver_keys=trusted_approver_keys,
    ):
        approved_rollback = True
    return approved_rollback, pre_recovered


def recover_uncertain_promotion(
    cp: CutoverCheckpoint,
    *,
    state: ReconcileState,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
    host_states: Mapping[str, str],
    persist_state: Callable[[], None],
    verified_release: VerifiedSuiteRelease | None = None,
    approved_rollback: bool = False,
    recovered_from_unknown: bool = False,
) -> tuple[bool, ServiceReconcileOutcome | None]:
    """Inspect Gateway before candidate teardown to preserve an applied flip with a lost response.

    Returns ``(promoted, blocker_outcome)``:
    - ``(False, blocker)`` when Gateway readback is non-authoritative (caller MUST retain checkpoint).
    - ``(True, None)`` when Gateway is already serving ``cp`` and it has been durably promoted into
      ``last_known_good`` + predecessor retirement (caller MUST NOT stop ``cp``).
    - ``(False, None)`` when authoritative readback proves ``cp`` is not serving (safe to tear down).
    """
    try:
        route = gateway.inspect_serving_route(
            cp.service_name,
            slot=cp.slot,
            path_prefix=cp.path_prefix,
        )
    except (KomodoTimeoutError, TimeoutError):
        return (
            False,
            ServiceReconcileOutcome(
                service_name=cp.service_name,
                machine=cp.machine,
                action="converge",
                status="recovery_pending",
                generation=cp.generation,
                image=cp.image,
                workload_id=cp.candidate_workload_id,
                candidate_route_id=cp.candidate_route_id,
                recovered_from_unknown=recovered_from_unknown,
                resumed_from_phase=cp.phase,
                reason="serving-route-readback-timeout-before-teardown",
            ),
        )
    if not route.readback_authoritative:
        return (
            False,
            ServiceReconcileOutcome(
                service_name=cp.service_name,
                machine=cp.machine,
                action="converge",
                status="recovery_pending",
                generation=cp.generation,
                image=cp.image,
                workload_id=cp.candidate_workload_id,
                candidate_route_id=cp.candidate_route_id,
                recovered_from_unknown=recovered_from_unknown,
                resumed_from_phase=cp.phase,
                reason="inconclusive-serving-route-readback-before-teardown",
            ),
        )
    if not route_matches_checkpoint(route, cp):
        return (False, None)
    promoted_cp = CutoverCheckpoint(
        **{
            **cp.as_dict(),
            "phase": "flipped_serving",
            "serving_route_id": route.serving_route_id or cp.serving_route_id,
        }
    )
    state.active_cutovers[cp.service_name] = promoted_cp
    advance_release_floor_from_checkpoint(
        state,
        promoted_cp,
        verified_release=verified_release,
        approved_rollback=approved_rollback,
    )
    persist_state()
    outcome = complete_cutover_from_checkpoint(
        promoted_cp,
        state=state,
        gateway=gateway,
        komodo=komodo,
        host_states=host_states,
        persist_state=persist_state,
        verified_release=verified_release,
        approved_rollback=approved_rollback,
        resumed_from_phase="verified_candidate",
        recovered_from_unknown=recovered_from_unknown,
    )
    if outcome.status != "converged":
        return (False, outcome)
    return (True, None)


def resolve_stale_checkpoint(
    cp: CutoverCheckpoint,
    *,
    cp_rec: RecoveryOutcome,
    state: ReconcileState,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
    host_states: Mapping[str, str],
    persist_state: Callable[[], None],
    invalidate_cache: Callable[[str], None],
    verified_release: VerifiedSuiteRelease,
    approved_rollback: bool,
) -> ServiceReconcileOutcome | None:
    """Promote an already-serving verified candidate or safely tear down a settled stale one."""
    if cp.phase == "verified_candidate" and not cp.teardown_pending:
        promoted, blocker = recover_uncertain_promotion(
            cp,
            state=state,
            gateway=gateway,
            komodo=komodo,
            host_states=host_states,
            persist_state=persist_state,
            verified_release=verified_release,
            approved_rollback=approved_rollback,
            recovered_from_unknown=cp_rec.recovered_from_unknown,
        )
        if blocker is not None:
            return blocker
        if promoted:
            invalidate_cache(cp.service_name)
            return None
    is_staging_pending = cp.phase == "staging_pending"
    try:
        route_id_for_cleanup = resolve_candidate_route_id_for_cleanup(
            gateway, service_name=cp.service_name, cp=cp,
        )
    except (KomodoTimeoutError, TimeoutError):
        return ServiceReconcileOutcome(
            service_name=cp.service_name, machine=cp.machine, action="converge",
            status="recovery_pending", generation=cp.generation, image=cp.image,
            workload_id=cp.candidate_workload_id, candidate_route_id=cp.candidate_route_id,
            recovered_from_unknown=cp_rec.recovered_from_unknown, resumed_from_phase=cp.phase,
            reason="candidate-route-readback-timeout-before-teardown",
        )
    if is_staging_pending and route_id_for_cleanup in (None, ""):
        if route_id_for_cleanup is None and not cleanup_candidate_route_for_checkpoint(
            gateway, service_name=cp.service_name, cp=cp,
        ):
            return ServiceReconcileOutcome(
                service_name=cp.service_name, machine=cp.machine, action="converge",
                status="recovery_pending", generation=cp.generation, image=cp.image,
                workload_id=cp.candidate_workload_id, candidate_route_id=cp.candidate_route_id,
                recovered_from_unknown=cp_rec.recovered_from_unknown, resumed_from_phase=cp.phase,
                reason="candidate-route-cleanup-unconfirmed",
            )
        state.active_cutovers.pop(cp.service_name, None)
        persist_state()
        return None
    assert route_id_for_cleanup is not None
    recovered_stack = (
        cp_rec.live_state.stack_id
        if cp_rec.live_state is not None and cp_rec.live_state.stack_id
        else cp.candidate_stack_id
    )
    proved_absent = is_staging_pending or (
        (not cp.teardown_pending)
        and (
            cp_rec.unsent_canceled
            or (
                cp_rec.settled_status == "failed"
                and cp_rec.live_state is not None
                and cp_rec.live_state.readback_authoritative
                and not cp_rec.live_state.exists
            )
        )
    )
    invalidate_cache(cp.service_name)
    return teardown_failed_candidate(
        state=state,
        gateway=gateway,
        komodo=komodo,
        persist_state=persist_state,
        service_name=cp.service_name,
        machine=cp.machine,
        resource=physical_resource_id(cp.machine, cp.service_name),
        candidate_workload_id=cp.candidate_workload_id,
        candidate_route_id=route_id_for_cleanup,
        stack_id=recovered_stack,
        stop_workload=not proved_absent,
        recovered_from_unknown=cp_rec.recovered_from_unknown,
    )


def recover_cross_machine_checkpoint(
    cp: CutoverCheckpoint,
    *,
    plan_image: str,
    state: ReconcileState,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
    journal_factory: Callable[[str], NodeJournal],
    host_states: Mapping[str, str],
    persist_state: Callable[[], None],
    invalidate_cache: Callable[[str], None],
    verified_release: VerifiedSuiteRelease,
    approved_rollback: bool,
) -> tuple[int, bool, ServiceReconcileOutcome | None]:
    """Recover a stale checkpoint on its original machine before placement cleanup."""
    if host_states.get(cp.machine) != "reachable":
        return (
            0,
            False,
            ServiceReconcileOutcome(
                service_name=cp.service_name,
                machine=cp.machine,
                action="converge",
                status="recovery_pending",
                generation=cp.generation,
                image=plan_image,
                workload_id=cp.candidate_workload_id,
                candidate_route_id=cp.candidate_route_id,
                reason="prior-checkpoint-host-unreachable",
            ),
        )
    cp_resource = physical_resource_id(cp.machine, cp.service_name)
    try:
        cp_rec = recover_prior_operation(
            journal_factory(cp.machine),
            komodo,
            resource=cp_resource,
            machine=cp.machine,
            service_name=cp.service_name,
        )
    except (KomodoTimeoutError, TimeoutError):
        return (
            0,
            True,
            ServiceReconcileOutcome(
                service_name=cp.service_name,
                machine=cp.machine,
                action="converge",
                status="recovery_pending",
                generation=cp.generation,
                image=plan_image,
                workload_id=cp.candidate_workload_id,
                candidate_route_id=cp.candidate_route_id,
                recovered_from_unknown=True,
                reason="komodo-readback-timeout-fence-kept-unknown",
            ),
        )
    if cp_rec.blocker is not None:
        return (
            0,
            cp_rec.recovered_from_unknown,
            ServiceReconcileOutcome(
                service_name=cp.service_name,
                machine=cp.machine,
                action="converge",
                status="recovery_pending",
                generation=cp_rec.prior_generation,
                image=plan_image,
                workload_id=cp.candidate_workload_id,
                candidate_route_id=cp.candidate_route_id,
                recovered_from_unknown=cp_rec.recovered_from_unknown,
                reason=cp_rec.blocker,
            ),
        )
    blocker = resolve_stale_checkpoint(
        cp,
        cp_rec=cp_rec,
        state=state,
        gateway=gateway,
        komodo=komodo,
        host_states=host_states,
        persist_state=persist_state,
        invalidate_cache=invalidate_cache,
        verified_release=verified_release,
        approved_rollback=approved_rollback,
    )
    if blocker is not None:
        return (0, cp_rec.recovered_from_unknown, blocker)
    return (max(cp_rec.prior_generation, cp.generation), cp_rec.recovered_from_unknown, None)


def complete_cutover_from_checkpoint(
    cp: CutoverCheckpoint,
    *,
    state: ReconcileState,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
    host_states: Mapping[str, str],
    persist_state: Callable[[], None],
    verified_release: VerifiedSuiteRelease | None = None,
    approved_rollback: bool = False,
    resumed_from_phase: str | None = None,
    recovered_from_unknown: bool = False,
) -> ServiceReconcileOutcome:
    """Drive cutover deterministically from verified/flipped/drained through committed."""
    current = cp

    def _sync_release_floor_for_activation() -> None:
        advance_release_floor_from_checkpoint(
            state,
            current,
            verified_release=verified_release,
            approved_rollback=approved_rollback,
        )

    def _projected_predecessor_retirement() -> PendingRetirement | None:
        if (
            current.predecessor_workload_id
            and current.predecessor_workload_id != current.candidate_workload_id
            and current.predecessor_machine
        ):
            return PendingRetirement(
                service_name=current.service_name,
                machine=current.predecessor_machine,
                workload_id=current.predecessor_workload_id,
                stack_id=current.predecessor_stack_id,
                generation=current.predecessor_generation,
                route_id=current.predecessor_route_id,
            )
        return None

    if current.phase == "verified_candidate":
        already_serving_route_id: str | None = None
        if resumed_from_phase == "verified_candidate":
            try:
                live_route = gateway.inspect_serving_route(
                    current.service_name,
                    slot=current.slot,
                    path_prefix=current.path_prefix,
                )
            except (KomodoTimeoutError, TimeoutError):
                return ServiceReconcileOutcome(
                    service_name=current.service_name,
                    machine=current.machine,
                    action="converge",
                    status="recovery_pending",
                    generation=current.generation,
                    image=current.image,
                    workload_id=current.candidate_workload_id,
                    candidate_route_id=current.candidate_route_id,
                    recovered_from_unknown=recovered_from_unknown,
                    resumed_from_phase=resumed_from_phase,
                    reason="serving-route-readback-timeout",
                )
            if not live_route.readback_authoritative:
                return ServiceReconcileOutcome(
                    service_name=current.service_name,
                    machine=current.machine,
                    action="converge",
                    status="recovery_pending",
                    generation=current.generation,
                    image=current.image,
                    workload_id=current.candidate_workload_id,
                    candidate_route_id=current.candidate_route_id,
                    recovered_from_unknown=recovered_from_unknown,
                    resumed_from_phase=resumed_from_phase,
                    reason="inconclusive-serving-route-readback",
                )
            if route_matches_checkpoint(live_route, current):
                already_serving_route_id = live_route.serving_route_id or current.serving_route_id
            else:
                recheck_outcome = _check_candidate_readiness_or_teardown(
                    current,
                    resource=physical_resource_id(current.machine, current.service_name),
                    state=state,
                    gateway=gateway,
                    komodo=komodo,
                    persist_state=persist_state,
                    resumed_from_phase=resumed_from_phase,
                    recovered_from_unknown=recovered_from_unknown,
                )
                if recheck_outcome is not None:
                    return recheck_outcome
        if already_serving_route_id is not None:
            serving_route_id = already_serving_route_id
        else:
            projected_lkg = LastKnownGood(
                service_name=current.service_name, machine=current.machine,
                generation=current.generation, image=current.image,
                stack_id=current.candidate_stack_id or fallback_stack_id(current.candidate_workload_id),
                serving_route_id=current.serving_route_id or current.candidate_route_id,
                slot=current.slot, path_prefix=current.path_prefix,
                state_schema_version=current.state_schema_version,
                workload_id=current.candidate_workload_id, deployment_digest=current.desired_digest,
                suite_release_sha256=current.suite_release_sha256,
                converge_digest=current.converge_digest,
                external_exposure=copy.deepcopy(current.external_exposure),
            )
            if not state.can_accept_observed_service(current.service_name, lkg=projected_lkg):
                return ServiceReconcileOutcome(
                    service_name=current.service_name, machine=current.machine, action="converge",
                    status="recovery_pending", generation=current.generation, image=current.image,
                    workload_id=current.candidate_workload_id,
                    candidate_route_id=current.candidate_route_id,
                    recovered_from_unknown=recovered_from_unknown,
                    resumed_from_phase=resumed_from_phase, reason="observed-state-capacity-full",
                )
            projected_pending = _projected_predecessor_retirement()
            if (
                projected_pending is not None
                and not state.can_accept_pending_retirement(projected_pending)
            ):
                return ServiceReconcileOutcome(
                    service_name=current.service_name, machine=current.machine, action="converge",
                    status="recovery_pending", generation=current.generation, image=current.image,
                    workload_id=current.candidate_workload_id,
                    candidate_route_id=current.candidate_route_id,
                    recovered_from_unknown=recovered_from_unknown,
                    resumed_from_phase=resumed_from_phase, reason="pending-retirement-backlog-full",
                )
            try:
                serving_route_id = gateway.flip_serving_route(
                    current.service_name,
                    candidate_route_id=current.candidate_route_id,
                    generation=current.generation,
                    slot=current.slot,
                    path_prefix=current.path_prefix,
                )
            except (KomodoTimeoutError, TimeoutError):
                return ServiceReconcileOutcome(
                    service_name=current.service_name,
                    machine=current.machine,
                    action="converge",
                    status="gateway_timeout",
                    generation=current.generation,
                    image=current.image,
                    workload_id=current.candidate_workload_id,
                    candidate_route_id=current.candidate_route_id,
                    recovered_from_unknown=recovered_from_unknown,
                    resumed_from_phase=resumed_from_phase,
                    reason="gateway-flip-timeout-checkpoint-retained",
                )
        current = CutoverCheckpoint(
            **{**current.as_dict(), "phase": "flipped_serving", "serving_route_id": serving_route_id}
        )
        state.active_cutovers[current.service_name] = current
        _sync_release_floor_for_activation()
        persist_state()

    def _check_serving_ownership() -> ServiceReconcileOutcome | None:
        return verify_serving_ownership_for_retirement(
            current, gateway=gateway, route_matches=route_matches_checkpoint,
            state=state, sync_release_floor=_sync_release_floor_for_activation,
            persist_state=persist_state, resumed_from_phase=resumed_from_phase,
            recovered_from_unknown=recovered_from_unknown,
        )

    forced_cutoff_reason: str | None = None
    if current.phase == "flipped_serving":
        pending = _projected_predecessor_retirement()
        if cp.phase == "flipped_serving":
            if (pre_drain_blocker := _check_serving_ownership()) is not None:
                return pre_drain_blocker
        predecessor_stopped = False
        try:
            gateway.drain_and_fence_predecessor(
                current.service_name,
                predecessor_generation=current.predecessor_generation,
                active_generation=current.generation,
            )
        except (KomodoTimeoutError, TimeoutError):
            current, predecessor_stopped, cutoff_blocker = execute_predecessor_drain_cutoff(
                current, pending=pending, state=state, gateway=gateway, komodo=komodo,
                host_states=host_states, route_matches=route_matches_checkpoint,
                sync_release_floor=_sync_release_floor_for_activation,
                persist_state=persist_state, resumed_from_phase=resumed_from_phase,
                recovered_from_unknown=recovered_from_unknown,
            )
            if cutoff_blocker is not None:
                return cutoff_blocker
            forced_cutoff_reason = "predecessor-drain-budget-expired-forced-cutoff"
        if pending is not None and not predecessor_stopped:
            if (ownership_blocker := _check_serving_ownership()) is not None:
                return ownership_blocker
            defer_retirement = False
            if host_states.get(pending.machine) == "reachable":
                try:
                    komodo.stop_service(
                        current.service_name, machine=pending.machine,
                        resource=physical_resource_id(pending.machine, current.service_name),
                        preserve_volumes=True, workload_id=pending.workload_id,
                        stack_id=pending.stack_id,
                    )
                except (KomodoTimeoutError, TimeoutError, KomodoConvergeError):
                    defer_retirement = True
            else:
                defer_retirement = True
            if defer_retirement and pending not in state.pending_retirements:
                if not state.can_accept_pending_retirement(pending):
                    state.active_cutovers[current.service_name] = current
                    _sync_release_floor_for_activation()
                    persist_state()
                    return ServiceReconcileOutcome(
                        service_name=current.service_name, machine=current.machine,
                        action="converge", status="recovery_pending",
                        generation=current.generation, image=current.image,
                        workload_id=current.candidate_workload_id,
                        candidate_route_id=current.candidate_route_id,
                        serving_route_id=current.serving_route_id,
                        recovered_from_unknown=recovered_from_unknown,
                        resumed_from_phase=resumed_from_phase or current.phase,
                        reason="pending-retirement-backlog-full",
                    )
                state.pending_retirements.append(pending)
        current = CutoverCheckpoint(**{**current.as_dict(), "phase": "drained_predecessor"})
        state.active_cutovers[current.service_name] = current
        persist_state()

    if current.phase == "drained_predecessor":
        state.last_known_good[current.service_name] = LastKnownGood(
            service_name=current.service_name,
            machine=current.machine,
            generation=current.generation,
            image=current.image,
            stack_id=current.candidate_stack_id or fallback_stack_id(current.candidate_workload_id),
            serving_route_id=current.serving_route_id,
            slot=current.slot,
            path_prefix=current.path_prefix,
            state_schema_version=current.state_schema_version,
            workload_id=current.candidate_workload_id,
            deployment_digest=current.desired_digest,
            suite_release_sha256=current.suite_release_sha256,
            converge_digest=current.converge_digest,
            external_exposure=copy.deepcopy(current.external_exposure),
        )
        state.active_cutovers.pop(current.service_name, None)
        _sync_release_floor_for_activation()
        persist_state()

    return ServiceReconcileOutcome(
        service_name=current.service_name,
        machine=current.machine,
        action="converge",
        status="converged",
        generation=current.generation,
        image=current.image,
        workload_id=current.candidate_workload_id,
        candidate_route_id=current.candidate_route_id,
        serving_route_id=current.serving_route_id,
        recovered_from_unknown=recovered_from_unknown,
        resumed_from_phase=resumed_from_phase,
        volumes_preserved=True,
        volumes_deleted=False,
        reason=forced_cutoff_reason,
    )


def teardown_failed_candidate(
    *,
    state: ReconcileState,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
    persist_state: Callable[[], None],
    service_name: str,
    machine: str,
    resource: str,
    candidate_workload_id: str,
    candidate_route_id: str,
    stack_id: str | None = None,
    stop_workload: bool = True,
    recovered_from_unknown: bool = False,
) -> ServiceReconcileOutcome | None:
    """Stop failed candidate workload (preserving volumes) and remove its candidate route.

    Returns a per-service ``recovery_pending`` outcome retaining the checkpoint on timeout or
    deterministic Komodo stop error so independent sibling services continue reconciling.
    """
    existing_cp = state.active_cutovers.get(service_name)
    try:
        if stop_workload:
            komodo.stop_service(
                service_name,
                machine=machine,
                resource=resource,
                preserve_volumes=True,
                workload_id=candidate_workload_id,
                stack_id=stack_id,
            )
        gateway.remove_candidate_route(service_name, candidate_route_id=candidate_route_id)
    except (KomodoTimeoutError, TimeoutError, KomodoConvergeError) as exc:
        if existing_cp is not None:
            retained_cp = CutoverCheckpoint(
                **{
                    **existing_cp.as_dict(),
                    "candidate_stack_id": stack_id or existing_cp.candidate_stack_id,
                    "teardown_pending": True,
                }
            )
            state.active_cutovers[service_name] = retained_cp
            persist_state()
        reason = (
            "candidate-teardown-stop-failed-checkpoint-retained"
            if isinstance(exc, KomodoConvergeError)
            else "candidate-teardown-stop-timeout-checkpoint-retained"
        )
        return ServiceReconcileOutcome(
            service_name=service_name,
            machine=machine,
            action="converge",
            status="recovery_pending",
            generation=existing_cp.generation if existing_cp is not None else None,
            image=existing_cp.image if existing_cp is not None else None,
            workload_id=candidate_workload_id,
            candidate_route_id=candidate_route_id,
            recovered_from_unknown=recovered_from_unknown,
            resumed_from_phase=existing_cp.phase if existing_cp is not None else None,
            reason=reason,
        )
    state.active_cutovers.pop(service_name, None)
    persist_state()
    return None


def _check_candidate_readiness_or_teardown(
    cp: CutoverCheckpoint,
    *,
    resource: str,
    state: ReconcileState,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
    persist_state: Callable[[], None],
    invalidate_cache: Callable[[str], None] | None = None,
    resumed_from_phase: str | None = None,
    recovered_from_unknown: bool = False,
) -> ServiceReconcileOutcome | None:
    """Verify candidate readiness & state compatibility; return outcome on timeout or failure."""
    stack_id = cp.candidate_stack_id or fallback_stack_id(cp.candidate_workload_id)
    try:
        readiness = komodo.verify_candidate_readiness(
            cp.service_name,
            machine=cp.machine,
            resource=resource,
            stack_id=stack_id,
            expected_image=cp.image,
            expected_state_schema=cp.state_schema_version,
            compatible_from=cp.compatible_from,
        )
    except (KomodoTimeoutError, TimeoutError):
        return ServiceReconcileOutcome(
            service_name=cp.service_name,
            machine=cp.machine,
            action="converge",
            status="readiness_timeout",
            generation=cp.generation,
            image=cp.image,
            workload_id=cp.candidate_workload_id,
            candidate_route_id=cp.candidate_route_id,
            recovered_from_unknown=recovered_from_unknown,
            resumed_from_phase=resumed_from_phase,
            reason="candidate-readiness-timeout-checkpoint-retained",
        )
    if not readiness.ready or not readiness.state_compatible:
        if invalidate_cache is not None:
            invalidate_cache(cp.service_name)
        teardown_blocker = teardown_failed_candidate(
            state=state,
            gateway=gateway,
            komodo=komodo,
            persist_state=persist_state,
            service_name=cp.service_name,
            machine=cp.machine,
            resource=resource,
            candidate_workload_id=cp.candidate_workload_id,
            candidate_route_id=cp.candidate_route_id,
            stack_id=cp.candidate_stack_id,
            recovered_from_unknown=recovered_from_unknown,
        )
        if teardown_blocker is not None:
            return teardown_blocker
        fail_reason = (
            readiness.reason
            if readiness.reason
            else ("candidate-not-ready" if not readiness.ready else "state-schema-incompatible")
        )
        return ServiceReconcileOutcome(
            service_name=cp.service_name,
            machine=cp.machine,
            action="converge",
            status="rolled_back_candidate",
            generation=cp.generation,
            image=cp.image,
            workload_id=cp.candidate_workload_id,
            candidate_route_id=cp.candidate_route_id,
            recovered_from_unknown=recovered_from_unknown,
            resumed_from_phase=resumed_from_phase,
            reason=fail_reason,
        )
    return None


def verify_and_cutover(
    cp: CutoverCheckpoint,
    *,
    resource: str,
    state: ReconcileState,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
    host_states: Mapping[str, str],
    persist_state: Callable[[], None],
    invalidate_cache: Callable[[str], None],
    verified_release: VerifiedSuiteRelease | None = None,
    approved_rollback: bool = False,
    resumed_from_phase: str | None = None,
    recovered_from_unknown: bool = False,
) -> ServiceReconcileOutcome:
    """Step C readiness/state-schema verification + candidate teardown on failure + Step D."""
    assert cp.candidate_stack_id is not None
    failure = _check_candidate_readiness_or_teardown(
        cp,
        resource=resource,
        state=state,
        gateway=gateway,
        komodo=komodo,
        persist_state=persist_state,
        invalidate_cache=invalidate_cache,
        resumed_from_phase=resumed_from_phase,
        recovered_from_unknown=recovered_from_unknown,
    )
    if failure is not None:
        return failure

    verified_cp = CutoverCheckpoint(**{**cp.as_dict(), "phase": "verified_candidate"})
    state.active_cutovers[cp.service_name] = verified_cp
    persist_state()
    invalidate_cache(cp.service_name)
    return complete_cutover_from_checkpoint(
        verified_cp,
        state=state,
        gateway=gateway,
        komodo=komodo,
        host_states=host_states,
        persist_state=persist_state,
        verified_release=verified_release,
        approved_rollback=approved_rollback,
        resumed_from_phase=resumed_from_phase,
        recovered_from_unknown=recovered_from_unknown,
    )
