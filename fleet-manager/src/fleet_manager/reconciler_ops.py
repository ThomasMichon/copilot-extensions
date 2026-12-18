"""Preflight resolution, monotonic release-floor checks, and journal-fenced deletion helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .node_journal import NodeJournal
from .operations import OperationIntent
from .planning import PlanError, digest
from .reconciler_approvals import (
    CONFIG_MOUNTS,
    PreflightServicePlan,
    preflight_service,
    topological_service_order,
    vault_grants_for_service,
)
from .reconciler_journal import (
    RecoveryOutcome,
    build_terminal_receipt,
    intent_from_dict,
    journal_accept_named_external,
    journal_begin_external,
    journal_retain_evidence,
    physical_resource_id,
    recover_prior_operation,
    recover_staged_candidate_checkpoint,
)
from .reconciler_models import (
    CutoverCheckpoint,
    GatewayRouteAdapter,
    KomodoConvergeError,
    KomodoConvergenceAdapter,
    KomodoConvergeRequest,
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
from .suite_release import VerifiedSuiteRelease

__all__ = [
    "CONFIG_MOUNTS",
    "PreflightServicePlan",
    "advance_release_floor",
    "advance_release_floor_from_checkpoint",
    "build_converge_bundle",
    "check_release_floor",
    "complete_cutover_from_checkpoint",
    "next_candidate_identity",
    "preflight_service",
    "process_pending_retirements",
    "reconcile_deletion",
    "recover_cross_machine_checkpoint",
    "recover_staged_candidate_checkpoint",
    "recover_uncertain_promotion",
    "resolve_stale_checkpoint",
    "route_matches_checkpoint",
    "teardown_failed_candidate",
    "topological_service_order",
    "vault_grants_for_service",
]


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
    return f"{service_name}-gen-{next_gen}-{slot_label}", slot_label


def reconcile_deletion(
    service_name: str,
    *,
    state: ReconcileState,
    prev_service: Mapping[str, Any] | None,
    host_states: Mapping[str, str],
    dry_run: bool,
    authority: str,
    principal: str,
    account: str,
    gateway: GatewayRouteAdapter | None,
    komodo: KomodoConvergenceAdapter | None,
    journal_factory: Callable[[str], NodeJournal] | None,
    persist_state: Callable[[], None],
) -> ServiceReconcileOutcome:
    """Retire observed serving + candidate identities under the same NodeJournal fence."""
    lkg = state.last_known_good.get(service_name)
    cp = state.active_cutovers.get(service_name)

    observed_targets: dict[str, list[tuple[str | None, str | None]]] = {}
    if lkg is not None:
        observed_targets.setdefault(lkg.machine, []).append((lkg.workload_id or None, lkg.stack_id))
    if cp is not None:
        observed_targets.setdefault(cp.machine, []).append(
            (cp.candidate_workload_id, cp.candidate_stack_id)
        )
        if cp.predecessor_machine and cp.predecessor_workload_id:
            observed_targets.setdefault(cp.predecessor_machine, []).append(
                (cp.predecessor_workload_id, cp.predecessor_stack_id)
            )
    matching_retirements = [
        item for item in state.pending_retirements if item.service_name == service_name
    ]
    for item in matching_retirements:
        observed_targets.setdefault(item.machine, []).append((item.workload_id, item.stack_id))
    if not observed_targets and prev_service is not None:
        observed_targets[str(prev_service["placement"]["machine"])] = [(None, None)]

    target_machines = sorted(observed_targets)
    primary_machine = (
        lkg.machine
        if lkg is not None
        else (cp.machine if cp is not None else (target_machines[0] if target_machines else "unknown"))
    )
    if not target_machines or any(host_states.get(m) != "reachable" for m in target_machines):
        return ServiceReconcileOutcome(
            service_name=service_name,
            machine=primary_machine,
            action="delete",
            status="unknown",
            workload_id=lkg.workload_id if lkg else (cp.candidate_workload_id if cp else None),
            volumes_preserved=True,
            volumes_deleted=False,
            reason="host-unreachable-never-treated-as-absent",
        )

    gw = prev_service.get("gateway") if prev_service is not None else None
    slot = (
        lkg.slot
        if lkg is not None and lkg.slot is not None
        else (cp.slot if cp is not None else (str(gw["slot"]) if isinstance(gw, Mapping) else None))
    )
    path_prefix = (
        lkg.path_prefix
        if lkg is not None and lkg.path_prefix is not None
        else (
            cp.path_prefix
            if cp is not None
            else (str(gw["path_prefix"]) if isinstance(gw, Mapping) else None)
        )
    )
    if dry_run:
        return ServiceReconcileOutcome(
            service_name=service_name,
            machine=primary_machine,
            action="delete",
            status="planned_stop_and_unroute",
            workload_id=lkg.workload_id if lkg else (cp.candidate_workload_id if cp else None),
            volumes_preserved=True,
            volumes_deleted=False,
            reason="preserve-on-delete",
        )

    if gateway is None or komodo is None or journal_factory is None:
        raise PlanError(
            "live reconcile execution requires explicitly wired GatewayRouteAdapter, "
            "KomodoConvergenceAdapter, and journal_factory"
        )

    journals: dict[str, tuple[NodeJournal, str, int, list[tuple[str | None, str | None]]]] = {}
    recovered_any = False
    for machine in target_machines:
        resource = physical_resource_id(machine, service_name)
        journal = journal_factory(machine)
        rec = recover_prior_operation(
            journal, komodo, resource=resource, machine=machine, service_name=service_name
        )
        if rec.recovered_from_unknown:
            recovered_any = True
        if rec.blocker is not None:
            return ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="delete",
                status="unknown",
                generation=rec.prior_generation,
                workload_id=lkg.workload_id if lkg else None,
                recovered_from_unknown=rec.recovered_from_unknown,
                volumes_preserved=True,
                volumes_deleted=False,
                reason=f"prior-operation-unresolved-for-delete:{rec.blocker}",
            )
        settled_wids = {wid for wid, _sid in rec.settled_delete_targets if wid is not None}
        settled_pairs = set(rec.settled_delete_targets)
        remaining_for_machine = [
            (wid, sid)
            for wid, sid in observed_targets[machine]
            if (wid, sid) not in settled_pairs and (wid is None or wid not in settled_wids)
        ]
        journals[machine] = (journal, resource, rec.prior_generation, remaining_for_machine)

    fenced_intents: list[tuple[NodeJournal, Any, str, int]] = []
    for machine in target_machines:
        journal, resource, prior_gen, remaining_for_machine = journals[machine]
        if not remaining_for_machine:
            continue
        next_gen = prior_gen + 1
        workloads = [
            {"workload_id": wid, "stack_id": sid}
            for wid, sid in remaining_for_machine
        ]
        delete_effect: dict[str, Any] = {
            "action": "delete",
            "service_name": service_name,
            "machine": machine,
            "resource": resource,
            "generation": next_gen,
            "workloads": workloads,
            "slot": slot,
            "path_prefix": path_prefix,
            "preserve_volumes": True,
            "disable_auto_update": True,
        }
        dep_digest = digest(delete_effect)
        op_id = f"delete-{service_name}-g{next_gen}-{dep_digest[:12]}"
        intent = intent_from_dict(
            {
                "schema": "fleet-manager.operation-intent",
                "version": 1,
                "operation": op_id,
                "authority": authority,
                "principal": principal,
                "account": account,
                "target": machine,
                "generation": next_gen,
                "command": "manager.converge",
                "parameters": {"deployment": dep_digest},
            }
        )
        journal_accept_named_external(journal, intent, resource=resource)
        journal_retain_evidence(journal, intent, name="intended-effect", evidence=delete_effect)
        if not journal_begin_external(journal, intent):
            return ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="delete",
                status="refused_blind_retry",
                generation=next_gen,
                recovered_from_unknown=recovered_any,
                volumes_preserved=True,
                volumes_deleted=False,
                reason="journal-forbids-blind-retry",
            )
        fenced_intents.append((journal, intent, machine, next_gen))

    try:
        if cp is not None:
            gateway.remove_candidate_route(service_name, candidate_route_id=cp.candidate_route_id)
        gateway.unroute_service(service_name, slot=slot, path_prefix=path_prefix)
        seen_stops: set[tuple[str, str | None, str | None]] = set()
        for machine in target_machines:
            _journal, resource, _prior_gen, remaining_for_machine = journals[machine]
            for wid, sid in remaining_for_machine:
                stop_key = (machine, wid, sid)
                if stop_key in seen_stops:
                    continue
                seen_stops.add(stop_key)
                komodo.stop_service(
                    service_name,
                    machine=machine,
                    resource=resource,
                    preserve_volumes=True,
                    workload_id=wid,
                    stack_id=sid,
                )
    except (KomodoTimeoutError, TimeoutError):
        return ServiceReconcileOutcome(
            service_name=service_name,
            machine=primary_machine,
            action="delete",
            status="komodo_timeout",
            recovered_from_unknown=recovered_any,
            volumes_preserved=True,
            volumes_deleted=False,
            reason="komodo-stop-timeout-left-unknown-for-recovery",
        )

    for journal, intent, _machine, next_gen in fenced_intents:
        done_receipt = build_terminal_receipt(
            intent,
            status="succeeded",
            sequence=3,
            result_ref=f"deleted-g{next_gen}",
        )
        journal.reconcile(intent, done_receipt)

    state.last_known_good.pop(service_name, None)
    state.active_cutovers.pop(service_name, None)
    if matching_retirements:
        state.pending_retirements = [
            item for item in state.pending_retirements if item.service_name != service_name
        ]
    persist_state()
    return ServiceReconcileOutcome(
        service_name=service_name,
        machine=primary_machine,
        action="delete",
        status="stopped_and_unrouted",
        workload_id=lkg.workload_id if lkg else None,
        recovered_from_unknown=recovered_any,
        volumes_preserved=True,
        volumes_deleted=False,
        reason="preserve-on-delete",
    )


def route_matches_checkpoint(route: LiveGatewayRouteState, cp: CutoverCheckpoint) -> bool:
    """Return True if an authoritative Gateway serving route already serves this checkpoint."""
    if not route.readback_authoritative or not route.exists:
        return False
    if route.slot is not None and route.slot != cp.slot:
        return False
    if route.path_prefix is not None and route.path_prefix != cp.path_prefix:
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
    route = gateway.inspect_serving_route(
        cp.service_name,
        slot=cp.slot,
        path_prefix=cp.path_prefix,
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
    recovered_stack = (
        cp_rec.live_state.stack_id
        if cp_rec.live_state is not None and cp_rec.live_state.stack_id
        else cp.candidate_stack_id
    )
    proved_absent = (not cp.teardown_pending) and (
        cp_rec.unsent_canceled
        or (
            cp_rec.settled_status == "failed"
            and cp_rec.live_state is not None
            and cp_rec.live_state.readback_authoritative
            and not cp_rec.live_state.exists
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
        candidate_route_id=cp.candidate_route_id,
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
    cp_rec = recover_prior_operation(
        journal_factory(cp.machine),
        komodo,
        resource=cp_resource,
        machine=cp.machine,
        service_name=cp.service_name,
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

    if current.phase == "verified_candidate":
        already_serving_route_id: str | None = None
        if resumed_from_phase == "verified_candidate":
            live_route = gateway.inspect_serving_route(
                current.service_name,
                slot=current.slot,
                path_prefix=current.path_prefix,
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
        if already_serving_route_id is not None:
            serving_route_id = already_serving_route_id
        else:
            try:
                serving_route_id = gateway.flip_serving_route(
                    current.service_name,
                    candidate_route_id=current.candidate_route_id,
                    generation=current.generation,
                    slot=current.slot,
                    path_prefix=current.path_prefix,
                )
            except TimeoutError:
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

    if current.phase == "flipped_serving":
        try:
            gateway.drain_and_fence_predecessor(
                current.service_name,
                predecessor_generation=current.predecessor_generation,
                active_generation=current.generation,
            )
        except (KomodoTimeoutError, TimeoutError):
            state.active_cutovers[current.service_name] = current
            _sync_release_floor_for_activation()
            persist_state()
            return ServiceReconcileOutcome(
                service_name=current.service_name,
                machine=current.machine,
                action="converge",
                status="recovery_pending",
                generation=current.generation,
                image=current.image,
                workload_id=current.candidate_workload_id,
                candidate_route_id=current.candidate_route_id,
                serving_route_id=current.serving_route_id,
                recovered_from_unknown=recovered_from_unknown,
                resumed_from_phase=resumed_from_phase or current.phase,
                reason="predecessor-drain-timeout-checkpoint-retained",
            )
        if (
            current.predecessor_workload_id
            and current.predecessor_workload_id != current.candidate_workload_id
            and current.predecessor_machine
        ):
            pending = PendingRetirement(
                service_name=current.service_name,
                machine=current.predecessor_machine,
                workload_id=current.predecessor_workload_id,
                stack_id=current.predecessor_stack_id,
                generation=current.predecessor_generation,
                route_id=current.predecessor_route_id,
            )
            if host_states.get(current.predecessor_machine) == "reachable":
                try:
                    komodo.stop_service(
                        current.service_name,
                        machine=current.predecessor_machine,
                        resource=physical_resource_id(
                            current.predecessor_machine, current.service_name
                        ),
                        preserve_volumes=True,
                        workload_id=current.predecessor_workload_id,
                        stack_id=current.predecessor_stack_id,
                    )
                except (KomodoTimeoutError, TimeoutError, KomodoConvergeError):
                    if pending not in state.pending_retirements:
                        state.pending_retirements.append(pending)
            elif pending not in state.pending_retirements:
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
            stack_id=current.candidate_stack_id or f"stack-{current.candidate_workload_id}",
            serving_route_id=current.serving_route_id,
            slot=current.slot,
            path_prefix=current.path_prefix,
            state_schema_version=current.state_schema_version,
            workload_id=current.candidate_workload_id,
            deployment_digest=current.desired_digest,
            suite_release_sha256=current.suite_release_sha256,
            converge_digest=current.converge_digest,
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

    Returns a per-service ``recovery_pending`` outcome retaining the checkpoint on timeout so
    independent sibling services continue reconciling instead of aborting the pass.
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
    except (KomodoTimeoutError, TimeoutError):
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
            reason="candidate-teardown-stop-timeout-checkpoint-retained",
        )
    state.active_cutovers.pop(service_name, None)
    persist_state()
    return None


def process_pending_retirements(
    *,
    state: ReconcileState,
    komodo: KomodoConvergenceAdapter,
    host_states: Mapping[str, str],
    persist_state: Callable[[], None],
) -> tuple[PendingRetirement, ...]:
    """Retry deferred predecessor stops once their host returns; clear only on confirmed stop."""
    completed: list[PendingRetirement] = []
    remaining: list[PendingRetirement] = []
    for item in state.pending_retirements:
        if host_states.get(item.machine) != "reachable":
            remaining.append(item)
            continue
        try:
            komodo.stop_service(
                item.service_name,
                machine=item.machine,
                resource=physical_resource_id(item.machine, item.service_name),
                preserve_volumes=True,
                workload_id=item.workload_id,
                stack_id=item.stack_id,
            )
        except (KomodoTimeoutError, TimeoutError, KomodoConvergeError):
            remaining.append(item)
            continue
        completed.append(item)
    if completed:
        state.pending_retirements = remaining
        persist_state()
    return tuple(completed)


def build_converge_bundle(
    *,
    plan: PreflightServicePlan,
    verified_release: VerifiedSuiteRelease,
    resource: str,
    next_gen: int,
    candidate_workload_id: str,
    workload_slot: str,
    candidate_route_id: str,
    prior_lkg: LastKnownGood | None,
    authority: str,
    principal: str,
    account: str,
) -> tuple[CutoverCheckpoint, dict[str, Any], OperationIntent, KomodoConvergeRequest]:
    """Build checkpoint, intended-effect evidence, OperationIntent, and KomodoConvergeRequest."""
    state_custody: dict[str, Any] = {
        "mode": "fenced-handoff",
        "state_mount_path": "/state",
        "preserve_on_delete": True,
        "candidate_workload_id": candidate_workload_id,
        "predecessor_workload_id": (prior_lkg.workload_id or None) if prior_lkg is not None else None,
        "volumes": [str(v["name"]) for v in plan.volumes],
    }
    intended_effect: dict[str, Any] = {
        "action": "converge",
        "service_name": plan.service_name,
        "machine": plan.machine,
        "resource": resource,
        "workload_id": candidate_workload_id,
        "workload_slot": workload_slot,
        "generation": next_gen,
        "image": plan.image,
        "image_digest": plan.image_digest,
        "release_id": verified_release.release_id,
        "suite_release_sha256": verified_release.document_sha256,
        "desired_digest": plan.desired_digest,
        "config": plan.config,
        "config_mounts": list(CONFIG_MOUNTS),
        "volumes": list(plan.volumes),
        "resources": plan.resources,
        "state_mount_custody": state_custody,
        "disable_auto_update": True,
    }
    dep_digest = digest(intended_effect)
    operation_id = f"reconcile-{plan.service_name}-g{next_gen}-{dep_digest[:12]}"
    checkpoint = CutoverCheckpoint(
        service_name=plan.service_name,
        phase="staged_candidate",
        machine=plan.machine,
        generation=next_gen,
        candidate_workload_id=candidate_workload_id,
        candidate_route_id=candidate_route_id,
        image=plan.image,
        slot=plan.slot,
        path_prefix=plan.path_prefix,
        state_schema_version=plan.state_schema,
        compatible_from=plan.compatible_from,
        desired_digest=plan.desired_digest,
        suite_release_sha256=verified_release.document_sha256,
        suite_release_id=verified_release.release_id,
        suite_release_published_at=verified_release.published_at,
        suite_release_git_commit=verified_release.git_commit,
        operation_id=operation_id,
        converge_digest=dep_digest,
        predecessor_generation=prior_lkg.generation if prior_lkg is not None else None,
        predecessor_machine=prior_lkg.machine if prior_lkg is not None else None,
        predecessor_workload_id=(prior_lkg.workload_id or None) if prior_lkg is not None else None,
        predecessor_stack_id=prior_lkg.stack_id if prior_lkg is not None else None,
        predecessor_route_id=prior_lkg.serving_route_id if prior_lkg is not None else None,
    )
    intent = intent_from_dict(
        {
            "schema": "fleet-manager.operation-intent",
            "version": 1,
            "operation": operation_id,
            "authority": authority,
            "principal": principal,
            "account": account,
            "target": plan.machine,
            "generation": next_gen,
            "command": "manager.converge",
            "parameters": {"deployment": dep_digest},
        }
    )
    converge_req = KomodoConvergeRequest(
        service_name=plan.service_name,
        machine=plan.machine,
        resource=resource,
        generation=next_gen,
        image=plan.image,
        image_digest=plan.image_digest,
        config=plan.config,
        volumes=plan.volumes,
        resources=plan.resources,
        operation_id=operation_id,
        deployment_digest=dep_digest,
        disable_auto_update=True,
        workload_id=candidate_workload_id,
        workload_slot=workload_slot,
        config_mounts=CONFIG_MOUNTS,
        state_mount_custody=state_custody,
        readiness_probe=plan.readiness_probe,
        suite_release_sha256=verified_release.document_sha256,
    )
    return checkpoint, intended_effect, intent, converge_req
