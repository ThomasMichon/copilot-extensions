"""Preflight resolution, monotonic release-floor checks, and journal-fenced deletion helpers."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .node_journal import NodeJournal
from .operations import OperationIntent
from .planning import PlanError, digest
from .reconciler_approvals import (
    OverrideCompatibilityEvidence,
    verify_signed_rollback_approval,
)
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
    KomodoConvergeRequest,
    KomodoTimeoutError,
    LastKnownGood,
    PendingRetirement,
    ReconcileState,
    ReleaseFloor,
    ServiceReconcileOutcome,
)
from .suite_release import VerifiedServiceArtifact, VerifiedSuiteRelease

CONFIG_MOUNTS: tuple[dict[str, Any], ...] = ({"path": "/config", "read_only": True},)


@dataclass(frozen=True)
class PreflightServicePlan:
    """Validated pre-mutation plan for one desired service deployment."""

    service_name: str
    service_ref: str
    machine: str
    image: str
    image_digest: str
    state_schema: int
    compatible_from: int
    readiness_probe: dict[str, Any] | None
    slot: str
    path_prefix: str
    vault_grants: tuple[str, ...]
    volumes: tuple[dict[str, Any], ...]
    config: dict[str, Any]
    resources: dict[str, Any]
    desired_digest: str


def topological_service_order(service_deployments: Mapping[str, Mapping[str, Any]]) -> list[str]:
    ordered: list[str] = []
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        visited.add(name)
        for dep in service_deployments[name].get("depends_on", ()):
            visit(str(dep))
        ordered.append(name)

    for svc_name in sorted(service_deployments):
        visit(svc_name)
    return ordered


def vault_grants_for_service(service: Mapping[str, Any]) -> tuple[str, ...]:
    grants: set[str] = set()
    secrets = service.get("secrets")
    if isinstance(secrets, Mapping):
        for uri in secrets.values():
            if isinstance(uri, str):
                grants.add(uri)
    creds = service.get("credentials")
    if isinstance(creds, Mapping):
        for key in ("secretRef", "tokenRef"):
            val = creds.get(key)
            if isinstance(val, str):
                grants.add(val)
        vault_refs = creds.get("vaultRefs")
        if isinstance(vault_refs, Mapping):
            for uri in vault_refs.values():
                if isinstance(uri, str):
                    grants.add(uri)
        scopes = creds.get("scopes")
        if isinstance(scopes, list):
            for scope in scopes:
                if isinstance(scope, str):
                    grants.add(f"scope:{scope}")
    return tuple(sorted(grants))


def preflight_service(
    service_name: str,
    service: Mapping[str, Any],
    *,
    verified_release: VerifiedSuiteRelease,
    override_compat: Mapping[str, OverrideCompatibilityEvidence],
) -> PreflightServicePlan:
    """Resolve and validate artifact + digest-bound override compatibility BEFORE any mutation."""
    service_ref = str(service["service_ref"])
    machine = str(service["placement"]["machine"])
    artifact: VerifiedServiceArtifact | None = verified_release.service_for_ref(service_ref)
    override_image = service.get("image")

    if override_image is not None:
        image = str(override_image)
        if "@" not in image:
            raise PlanError(f"explicit image override for '{service_name}' must be @sha256 pinned")
        image_digest = image.split("@", 1)[1]
        if image_digest == "sha256:" + ("0" * 64):
            raise PlanError(f"explicit image override for '{service_name}' cannot use all-zero digest")
        if artifact is not None and artifact.image_digest == image_digest:
            schema_ver = artifact.state_schema_version
            compat_from = artifact.compatible_from
            probe = copy.deepcopy(artifact.readiness_probe)
        else:
            ev = override_compat.get(image_digest)
            if ev is None:
                raise PlanError(
                    f"explicit image override for '{service_name}' ({image_digest}) requires "
                    "digest-bound state compatibility evidence matching that exact @sha256 digest"
                )
            if ev.service_ref is not None and ev.service_ref != service_ref:
                raise PlanError(
                    f"override compatibility service_ref mismatch for '{service_name}'"
                )
            schema_ver = ev.state_schema_version
            compat_from = ev.compatible_from
            probe = copy.deepcopy(ev.readiness_probe)
    else:
        if artifact is None:
            raise PlanError(f"serviceRef '{service_ref}' is not present in verified suite-release")
        image = artifact.image
        image_digest = artifact.image_digest
        schema_ver = artifact.state_schema_version
        compat_from = artifact.compatible_from
        probe = copy.deepcopy(artifact.readiness_probe)

    gw = service.get("gateway")
    slot = str(gw["slot"]) if isinstance(gw, Mapping) else f"{service_name}-slot"
    path_prefix = str(gw["path_prefix"]) if isinstance(gw, Mapping) else f"/{service_name}"
    vault_grants = vault_grants_for_service(service)
    volumes = tuple(copy.deepcopy(v) for v in service["storage"]["volumes"])
    config = copy.deepcopy(dict(service.get("config", {})))
    resources = copy.deepcopy(dict(service["resources"]))
    desired_payload: dict[str, Any] = {
        "service_name": service_name,
        "service_ref": service_ref,
        "machine": machine,
        "image": image,
        "image_digest": image_digest,
        "suite_release_sha256": verified_release.document_sha256,
        "state_schema_version": schema_ver,
        "compatible_from": compat_from,
        "slot": slot,
        "path_prefix": path_prefix,
        "vault_grants": list(vault_grants),
        "config": config,
        "config_mounts": list(CONFIG_MOUNTS),
        "volumes": list(volumes),
        "resources": resources,
        "disable_auto_update": True,
    }
    return PreflightServicePlan(
        service_name=service_name,
        service_ref=service_ref,
        machine=machine,
        image=image,
        image_digest=image_digest,
        state_schema=schema_ver,
        compatible_from=compat_from,
        readiness_probe=probe,
        slot=slot,
        path_prefix=path_prefix,
        vault_grants=vault_grants,
        volumes=volumes,
        config=config,
        resources=resources,
        desired_digest=digest(desired_payload),
    )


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


def check_release_floor(
    state: ReconcileState,
    verified_release: VerifiedSuiteRelease,
    *,
    source_revision: str,
    rollback_approval: Mapping[str, object] | None,
    trusted_approver_keys: Mapping[str, str | bytes],
) -> bool:
    """Enforce persisted monotonic release floor; return True if this is an approved rollback."""
    floor = state.release_floor
    if floor is None or verified_release.document_sha256 == floor.suite_release_sha256:
        return False
    is_downgrade = (
        verified_release.published_at < floor.published_at
        or (
            verified_release.published_at == floor.published_at
            and verified_release.document_sha256 != floor.suite_release_sha256
        )
        or verified_release.document_sha256 in floor.superseded_release_sha256s
    )
    if not is_downgrade:
        return False
    if rollback_approval is None:
        raise PlanError(
            "release downgrade/rollback rejected by persisted release_floor; "
            "signed rollback approval bound to (from_release_sha256, to_release_sha256) is required"
        )
    verify_signed_rollback_approval(
        rollback_approval,
        trusted_approver_keys=trusted_approver_keys,
        expected_from_release_sha256=floor.suite_release_sha256,
        expected_to_release_sha256=verified_release.document_sha256,
        expected_source_revision=source_revision,
    )
    return True


def advance_release_floor(
    state: ReconcileState,
    verified_release: VerifiedSuiteRelease,
    *,
    approved_rollback: bool,
) -> bool:
    """Update monotonic release floor in state; returns True when state changed."""
    floor = state.release_floor
    if floor is None:
        superseded: tuple[str, ...] = ()
    elif floor.suite_release_sha256 == verified_release.document_sha256:
        return False
    elif approved_rollback:
        superseded = tuple(
            sorted(
                (set(floor.superseded_release_sha256s) - {verified_release.document_sha256})
                | {floor.suite_release_sha256}
            )
        )
    else:
        superseded = tuple(
            sorted(set(floor.superseded_release_sha256s) | {floor.suite_release_sha256})
        )
    state.release_floor = ReleaseFloor(
        release_id=verified_release.release_id,
        suite_release_sha256=verified_release.document_sha256,
        published_at=verified_release.published_at,
        git_commit=verified_release.git_commit,
        superseded_release_sha256s=superseded,
    )
    return True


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

    journals: dict[str, tuple[NodeJournal, str, int]] = {}
    for machine in target_machines:
        resource = physical_resource_id(machine, service_name)
        journal = journal_factory(machine)
        rec = recover_prior_operation(
            journal, komodo, resource=resource, machine=machine, service_name=service_name
        )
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
        journals[machine] = (journal, resource, rec.prior_generation)

    fenced_intents: list[tuple[NodeJournal, Any, str, int]] = []
    for machine in target_machines:
        journal, resource, prior_gen = journals[machine]
        next_gen = prior_gen + 1
        workloads = [
            {"workload_id": wid, "stack_id": sid}
            for wid, sid in observed_targets[machine]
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
            resource = physical_resource_id(machine, service_name)
            for wid, sid in observed_targets[machine]:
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
        volumes_preserved=True,
        volumes_deleted=False,
        reason="preserve-on-delete",
    )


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
        if (
            verified_release is not None
            and current.suite_release_sha256 == verified_release.document_sha256
        ):
            advance_release_floor(
                state, verified_release, approved_rollback=approved_rollback
            )

    if current.phase == "verified_candidate":
        serving_route_id = gateway.flip_serving_route(
            current.service_name,
            candidate_route_id=current.candidate_route_id,
            generation=current.generation,
            slot=current.slot,
            path_prefix=current.path_prefix,
        )
        current = CutoverCheckpoint(
            **{**current.as_dict(), "phase": "flipped_serving", "serving_route_id": serving_route_id}
        )
        state.active_cutovers[current.service_name] = current
        _sync_release_floor_for_activation()
        persist_state()

    if current.phase == "flipped_serving":
        gateway.drain_and_fence_predecessor(
            current.service_name,
            predecessor_generation=current.predecessor_generation,
            active_generation=current.generation,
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
) -> None:
    """Stop failed candidate workload (preserving volumes) and remove its candidate route."""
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
    state.active_cutovers.pop(service_name, None)
    persist_state()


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
