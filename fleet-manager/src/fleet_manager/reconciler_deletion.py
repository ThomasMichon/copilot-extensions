"""Journal-fenced service deletion and deferred predecessor retirement helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .node_journal import NodeJournal
from .planning import PlanError, canonical, digest, identifier
from .reconciler_approvals import delete_operation_id
from .reconciler_journal import (
    build_terminal_receipt,
    intent_from_dict,
    journal_accept_named_external,
    journal_begin_external,
    journal_retain_evidence,
    physical_resource_id,
    recover_prior_operation,
)
from .reconciler_models import (
    CutoverCheckpoint,
    GatewayRouteAdapter,
    KomodoConvergeError,
    KomodoConvergenceAdapter,
    KomodoTimeoutError,
    PendingRetirement,
    ReconcileState,
    ServiceReconcileOutcome,
)
from .reconciler_staging import (
    MAX_EXTERNAL_EVIDENCE_BYTES,
    resolve_candidate_route_id_for_cleanup,
)

MAX_DELETE_WORKLOADS_PER_INTENT = 250
MAX_PREDECESSOR_DRAIN_ATTEMPTS = 3

__all__ = [
    "MAX_DELETE_WORKLOADS_PER_INTENT",
    "MAX_PREDECESSOR_DRAIN_ATTEMPTS",
    "execute_predecessor_drain_cutoff",
    "process_pending_retirements",
    "reconcile_deletion",
]


def _build_delete_effect(
    *,
    service_name: str,
    machine: str,
    resource: str,
    generation: int,
    targets: list[tuple[str | None, str | None]],
    slot: str | None,
    path_prefix: str | None,
) -> dict[str, Any]:
    return {
        "action": "delete",
        "service_name": service_name,
        "machine": machine,
        "resource": resource,
        "generation": generation,
        "workloads": [{"workload_id": wid, "stack_id": sid} for wid, sid in targets],
        "slot": slot,
        "path_prefix": path_prefix,
        "preserve_volumes": True,
        "disable_auto_update": True,
    }


def _select_bounded_delete_batch(
    remaining: list[tuple[str | None, str | None]],
    *,
    service_name: str,
    machine: str,
    resource: str,
    generation: int,
    slot: str | None,
    path_prefix: str | None,
) -> tuple[list[tuple[str | None, str | None]], dict[str, Any], bool]:
    """Select the largest prefix of targets whose complete canonical delete effect fits 65,536 bytes."""
    limit = min(len(remaining), MAX_DELETE_WORKLOADS_PER_INTENT)
    if limit == 0:
        effect = _build_delete_effect(
            service_name=service_name,
            machine=machine,
            resource=resource,
            generation=generation,
            targets=[],
            slot=slot,
            path_prefix=path_prefix,
        )
        return ([], effect, False)

    def _fits(count: int) -> dict[str, Any] | None:
        effect = _build_delete_effect(
            service_name=service_name,
            machine=machine,
            resource=resource,
            generation=generation,
            targets=remaining[:count],
            slot=slot,
            path_prefix=path_prefix,
        )
        try:
            encoded = canonical(effect)
        except PlanError:
            return None
        return effect if len(encoded) <= MAX_EXTERNAL_EVIDENCE_BYTES else None

    full_effect = _fits(limit)
    if full_effect is not None:
        return (remaining[:limit], full_effect, limit < len(remaining))

    lo, hi = 1, limit
    best_count = 0
    best_effect: dict[str, Any] | None = None
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = _fits(mid)
        if candidate is not None:
            best_count = mid
            best_effect = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    if best_effect is None or best_count == 0:
        raise PlanError(
            f"single delete target journal evidence exceeds {MAX_EXTERNAL_EVIDENCE_BYTES}-byte limit"
        )
    return (remaining[:best_count], best_effect, best_count < len(remaining))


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
        observed_targets.setdefault(cp.machine, [])
        if cp.phase != "staging_pending":
            observed_targets[cp.machine].append(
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

    for machine in target_machines:
        identifier(machine, "delete target machine")
        physical_resource_id(machine, service_name)

    journals: dict[
        str, tuple[NodeJournal, str, int, list[tuple[str | None, str | None]], dict[str, Any] | None]
    ] = {}
    recovered_any = False
    has_remaining_delete_batches = False
    for machine in target_machines:
        resource = physical_resource_id(machine, service_name)
        journal = journal_factory(machine)
        try:
            rec = recover_prior_operation(
                journal, komodo, resource=resource, machine=machine, service_name=service_name
            )
        except (KomodoTimeoutError, TimeoutError):
            return ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="delete",
                status="recovery_pending",
                workload_id=lkg.workload_id if lkg else (cp.candidate_workload_id if cp else None),
                recovered_from_unknown=True,
                volumes_preserved=True,
                volumes_deleted=False,
                reason="komodo-readback-timeout-fence-kept-unknown",
            )
        if rec.recovered_from_unknown:
            recovered_any = True
        if rec.blocker is not None:
            return ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="delete",
                status="recovery_pending" if rec.timed_out else "unknown",
                generation=rec.prior_generation,
                workload_id=lkg.workload_id if lkg else (cp.candidate_workload_id if cp else None),
                recovered_from_unknown=rec.recovered_from_unknown,
                volumes_preserved=True,
                volumes_deleted=False,
                reason=f"prior-operation-unresolved-for-delete:{rec.blocker}",
            )
        settled_wids = {wid for wid, _sid in rec.settled_delete_targets if wid is not None}
        settled_pairs = set(rec.settled_delete_targets)
        remaining_for_machine: list[tuple[str | None, str | None]] = []
        seen_machine_targets: set[tuple[str | None, str | None]] = set()
        for wid, sid in observed_targets[machine]:
            if (wid, sid) in settled_pairs or (wid is not None and wid in settled_wids):
                continue
            if (wid, sid) in seen_machine_targets:
                continue
            seen_machine_targets.add((wid, sid))
            remaining_for_machine.append((wid, sid))
        batch, delete_effect_pre, machine_has_more = _select_bounded_delete_batch(
            remaining_for_machine,
            service_name=service_name,
            machine=machine,
            resource=resource,
            generation=rec.prior_generation + 1,
            slot=slot,
            path_prefix=path_prefix,
        )
        journals[machine] = (
            journal,
            resource,
            rec.prior_generation,
            batch,
            delete_effect_pre if batch else None,
        )
        if machine_has_more:
            has_remaining_delete_batches = True

    fenced_intents: list[tuple[NodeJournal, Any, str, int]] = []
    for machine in target_machines:
        journal, resource, prior_gen, remaining_for_machine, delete_effect = journals[machine]
        if not remaining_for_machine or delete_effect is None:
            continue
        next_gen = prior_gen + 1
        dep_digest = digest(delete_effect)
        op_id = delete_operation_id(service_name, generation=next_gen, deployment_digest=dep_digest)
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
            route_id_to_remove = resolve_candidate_route_id_for_cleanup(
                gateway,
                service_name=service_name,
                cp=cp,
            )
            gateway.remove_candidate_route(service_name, candidate_route_id=route_id_to_remove)
        gateway.unroute_service(service_name, slot=slot, path_prefix=path_prefix)
        seen_stops: set[tuple[str, str | None, str | None]] = set()
        for machine in target_machines:
            _journal, resource, _prior_gen, remaining_for_machine, _effect = journals[machine]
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
    except (KomodoTimeoutError, TimeoutError, KomodoConvergeError) as exc:
        is_converge_err = isinstance(exc, KomodoConvergeError)
        return ServiceReconcileOutcome(
            service_name=service_name,
            machine=primary_machine,
            action="delete",
            status="recovery_pending" if is_converge_err else "komodo_timeout",
            recovered_from_unknown=recovered_any,
            volumes_preserved=True,
            volumes_deleted=False,
            reason=(
                "komodo-stop-failed-left-unknown-for-recovery"
                if is_converge_err
                else "komodo-stop-timeout-left-unknown-for-recovery"
            ),
        )

    for journal, intent, _machine, next_gen in fenced_intents:
        done_receipt = build_terminal_receipt(
            intent,
            status="succeeded",
            sequence=3,
            result_ref=f"deleted-g{next_gen}",
        )
        journal.reconcile(intent, done_receipt)

    if has_remaining_delete_batches:
        stopped_triples = {
            (machine, wid, sid)
            for machine in target_machines
            for wid, sid in journals[machine][3]
        }
        state.pending_retirements = [
            item
            for item in state.pending_retirements
            if not (
                item.service_name == service_name
                and (item.machine, item.workload_id, item.stack_id) in stopped_triples
            )
        ]
        persist_state()
        return ServiceReconcileOutcome(
            service_name=service_name,
            machine=primary_machine,
            action="delete",
            status="recovery_pending",
            workload_id=lkg.workload_id if lkg else None,
            recovered_from_unknown=recovered_any,
            volumes_preserved=True,
            volumes_deleted=False,
            reason="delete-retirement-batch-remaining",
        )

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


def execute_predecessor_drain_cutoff(
    current: CutoverCheckpoint,
    *,
    pending: PendingRetirement | None,
    state: ReconcileState,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
    host_states: Mapping[str, str],
    route_matches: Callable[[Any, CutoverCheckpoint], bool],
    sync_release_floor: Callable[[], None],
    persist_state: Callable[[], None],
    resumed_from_phase: str | None,
    recovered_from_unknown: bool,
) -> tuple[CutoverCheckpoint, bool, ServiceReconcileOutcome | None]:
    """Enforce bounded drain handoff budget; on expiry apply exact-target cutoff with exclusive-writer check.

    Returns ``(updated_checkpoint, predecessor_already_stopped, blocker_outcome)``.
    When ``blocker_outcome`` is ``None``, the caller may transition to ``drained_predecessor``
    and commit the healthy incoming generation.
    """
    next_attempts = current.drain_timeout_attempts + 1
    updated = CutoverCheckpoint(**{**current.as_dict(), "drain_timeout_attempts": next_attempts})
    if next_attempts < MAX_PREDECESSOR_DRAIN_ATTEMPTS:
        state.active_cutovers[updated.service_name] = updated
        sync_release_floor()
        persist_state()
        return (
            updated,
            False,
            ServiceReconcileOutcome(
                service_name=updated.service_name,
                machine=updated.machine,
                action="converge",
                status="recovery_pending",
                generation=updated.generation,
                image=updated.image,
                workload_id=updated.candidate_workload_id,
                candidate_route_id=updated.candidate_route_id,
                serving_route_id=updated.serving_route_id,
                recovered_from_unknown=recovered_from_unknown,
                resumed_from_phase=resumed_from_phase or updated.phase,
                reason="predecessor-drain-timeout-checkpoint-retained",
            ),
        )

    # Budget expired: recheck authoritative serving route before applying exact-target cutoff.
    try:
        live_route = gateway.inspect_serving_route(
            updated.service_name,
            slot=updated.slot,
            path_prefix=updated.path_prefix,
        )
    except (KomodoTimeoutError, TimeoutError):
        state.active_cutovers[updated.service_name] = updated
        sync_release_floor()
        persist_state()
        return (
            updated,
            False,
            ServiceReconcileOutcome(
                service_name=updated.service_name,
                machine=updated.machine,
                action="converge",
                status="recovery_pending",
                generation=updated.generation,
                image=updated.image,
                workload_id=updated.candidate_workload_id,
                candidate_route_id=updated.candidate_route_id,
                serving_route_id=updated.serving_route_id,
                recovered_from_unknown=recovered_from_unknown,
                resumed_from_phase=resumed_from_phase or updated.phase,
                reason="predecessor-forced-cutoff-route-readback-timeout",
            ),
        )
    if not live_route.readback_authoritative or not route_matches(live_route, updated):
        state.active_cutovers[updated.service_name] = updated
        sync_release_floor()
        persist_state()
        return (
            updated,
            False,
            ServiceReconcileOutcome(
                service_name=updated.service_name,
                machine=updated.machine,
                action="converge",
                status="recovery_pending",
                generation=updated.generation,
                image=updated.image,
                workload_id=updated.candidate_workload_id,
                candidate_route_id=updated.candidate_route_id,
                serving_route_id=updated.serving_route_id,
                recovered_from_unknown=recovered_from_unknown,
                resumed_from_phase=resumed_from_phase or updated.phase,
                reason="predecessor-forced-cutoff-serving-ownership-unconfirmed",
            ),
        )

    if pending is None:
        return (updated, True, None)

    is_cross_machine = pending.machine != updated.machine

    def _defer_cross_machine_predecessor() -> tuple[CutoverCheckpoint, bool, ServiceReconcileOutcome | None]:
        if pending not in state.pending_retirements:
            if not state.can_accept_pending_retirement(pending):
                state.active_cutovers[updated.service_name] = updated
                sync_release_floor()
                persist_state()
                return (
                    updated,
                    False,
                    ServiceReconcileOutcome(
                        service_name=updated.service_name,
                        machine=updated.machine,
                        action="converge",
                        status="recovery_pending",
                        generation=updated.generation,
                        image=updated.image,
                        workload_id=updated.candidate_workload_id,
                        candidate_route_id=updated.candidate_route_id,
                        serving_route_id=updated.serving_route_id,
                        recovered_from_unknown=recovered_from_unknown,
                        resumed_from_phase=resumed_from_phase or updated.phase,
                        reason="pending-retirement-backlog-full",
                    ),
                )
            state.pending_retirements.append(pending)
        return (updated, True, None)

    if host_states.get(pending.machine) != "reachable":
        if is_cross_machine:
            return _defer_cross_machine_predecessor()
        state.active_cutovers[updated.service_name] = updated
        sync_release_floor()
        persist_state()
        return (
            updated,
            False,
            ServiceReconcileOutcome(
                service_name=updated.service_name,
                machine=updated.machine,
                action="converge",
                status="recovery_pending",
                generation=updated.generation,
                image=updated.image,
                workload_id=updated.candidate_workload_id,
                candidate_route_id=updated.candidate_route_id,
                serving_route_id=updated.serving_route_id,
                recovered_from_unknown=recovered_from_unknown,
                resumed_from_phase=resumed_from_phase or updated.phase,
                reason="predecessor-forced-cutoff-pending-exclusive-writer",
            ),
        )
    try:
        komodo.stop_service(
            updated.service_name,
            machine=pending.machine,
            resource=physical_resource_id(pending.machine, updated.service_name),
            preserve_volumes=True,
            workload_id=pending.workload_id,
            stack_id=pending.stack_id,
        )
    except (KomodoTimeoutError, TimeoutError, KomodoConvergeError):
        if is_cross_machine:
            return _defer_cross_machine_predecessor()
        state.active_cutovers[updated.service_name] = updated
        sync_release_floor()
        persist_state()
        return (
            updated,
            False,
            ServiceReconcileOutcome(
                service_name=updated.service_name,
                machine=updated.machine,
                action="converge",
                status="recovery_pending",
                generation=updated.generation,
                image=updated.image,
                workload_id=updated.candidate_workload_id,
                candidate_route_id=updated.candidate_route_id,
                serving_route_id=updated.serving_route_id,
                recovered_from_unknown=recovered_from_unknown,
                resumed_from_phase=resumed_from_phase or updated.phase,
                reason="predecessor-forced-cutoff-pending-exclusive-writer",
            ),
        )
    return (updated, True, None)
