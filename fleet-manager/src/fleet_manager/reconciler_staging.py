"""Deterministic candidate staging, dependency readiness checks, and converge bundle builders."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from typing import Any

from .admission_policy import validate_compiled_manifest
from .node_journal import NodeJournal
from .operations import OperationIntent
from .planning import PlanError, canonical, digest
from .reconciler_approvals import (
    CONFIG_MOUNTS,
    PreflightServicePlan,
    candidate_staging_key,
    converge_operation_id,
)
from .reconciler_journal import (
    build_terminal_receipt,
    intent_from_dict,
    journal_accept_named_external,
    journal_begin_external,
    journal_retain_evidence,
    observe_live_serving_state,
    physical_resource_id,
)
from .reconciler_models import (
    CandidateRouteSpec,
    CutoverCheckpoint,
    GatewayRouteAdapter,
    KomodoConvergeError,
    KomodoConvergenceAdapter,
    KomodoConvergeRequest,
    KomodoTimeoutError,
    LastKnownGood,
    ReconcileState,
    ServiceReconcileOutcome,
)
from .suite_release import VerifiedSuiteRelease

__all__ = [
    "MAX_EXTERNAL_EVIDENCE_BYTES",
    "build_converge_bundle",
    "build_converge_intended_effect",
    "candidate_staging_key",
    "cleanup_candidate_route_for_checkpoint",
    "converge_candidate_with_journal",
    "inspect_candidate_route_by_key",
    "preflight_service_journal_evidence",
    "resolve_admission_baseline",
    "resolve_candidate_route_id_for_cleanup",
    "stage_or_resume_candidate_route",
    "unready_dependencies_for_service",
    "validate_journal_evidence_bounds",
]

# Matches NodeJournal.retain_external_evidence() canonical byte limit (node_journal.py).
MAX_EXTERNAL_EVIDENCE_BYTES = 65536


def resolve_admission_baseline(
    *,
    state: ReconcileState,
    compiled_previous: dict[str, Any] | None,
    dry_run: bool,
) -> dict[str, Any] | None:
    """Validate or derive the live admission baseline against durable admitted_manifest_digest."""
    if not dry_run:
        if state.admitted_manifest_digest is None:
            if compiled_previous is not None:
                raise PlanError(
                    "cannot supply previous_manifest before an initial bootstrap manifest "
                    "has been durably admitted"
                )
            return None
        if compiled_previous is not None:
            if str(compiled_previous["canonical_digest"]) != state.admitted_manifest_digest:
                raise PlanError(
                    "previous_manifest digest does not match durable admitted_manifest_digest"
                )
            return compiled_previous
        if state.admitted_manifest is not None:
            durable_prev = validate_compiled_manifest(state.admitted_manifest, "admitted_manifest")
            if str(durable_prev["canonical_digest"]) != state.admitted_manifest_digest:
                raise PlanError(
                    "durable admitted_manifest digest does not match admitted_manifest_digest"
                )
            return copy.deepcopy(durable_prev)
        raise PlanError(
            "previous_manifest matching durable admitted_manifest_digest is required "
            "when no durable admitted_manifest snapshot is stored"
        )
    if compiled_previous is None and state.admitted_manifest is not None:
        return copy.deepcopy(
            validate_compiled_manifest(state.admitted_manifest, "admitted_manifest")
        )
    return compiled_previous


def inspect_candidate_route_by_key(
    gateway: GatewayRouteAdapter,
    *,
    service_name: str,
    staging_key: str,
) -> str | None:
    """Query an optional Gateway staging-key readback hook for an applied candidate route ID."""
    if not staging_key:
        return None
    inspect_fn = getattr(gateway, "inspect_candidate_route", None)
    if not callable(inspect_fn) or not bool(getattr(gateway, "supports_staging_key_lookup", True)):
        return None
    found = inspect_fn(service_name, staging_key=staging_key)
    return found if isinstance(found, str) and found else None


def resolve_candidate_route_id_for_cleanup(
    gateway: GatewayRouteAdapter,
    *,
    service_name: str,
    cp: CutoverCheckpoint,
) -> str | None:
    """Resolve the exact candidate route ID to remove; returns None when lookup is unsupported."""
    if cp.phase == "staging_pending":
        key = cp.staging_key or cp.candidate_route_id
        inspect_fn = getattr(gateway, "inspect_candidate_route", None)
        if callable(inspect_fn) and bool(getattr(gateway, "supports_staging_key_lookup", True)):
            found = inspect_fn(service_name, staging_key=key)
            return found if isinstance(found, str) and found else ""
        return None
    return cp.candidate_route_id


def cleanup_candidate_route_for_checkpoint(
    gateway: GatewayRouteAdapter,
    *,
    service_name: str,
    cp: CutoverCheckpoint,
) -> bool:
    """Remove any candidate route for ``cp``; return False if staging_pending cleanup is unconfirmed."""
    if cp.phase != "staging_pending":
        gateway.remove_candidate_route(service_name, candidate_route_id=cp.candidate_route_id)
        return True
    key = cp.staging_key or cp.candidate_route_id
    inspect_fn = getattr(gateway, "inspect_candidate_route", None)
    has_inspect = callable(inspect_fn) and bool(getattr(gateway, "supports_staging_key_lookup", True))
    remove_by_key_fn = getattr(gateway, "remove_candidate_route_by_staging_key", None)
    has_remove_by_key = callable(remove_by_key_fn) and bool(
        getattr(gateway, "supports_remove_by_staging_key", True)
    )
    if has_inspect:
        assert callable(inspect_fn)
        found = inspect_fn(service_name, staging_key=key)
        if isinstance(found, str) and found:
            gateway.remove_candidate_route(service_name, candidate_route_id=found)
            return True
        if has_remove_by_key:
            assert callable(remove_by_key_fn)
            remove_by_key_fn(service_name, staging_key=key)
        return True
    if has_remove_by_key:
        assert callable(remove_by_key_fn)
        remove_by_key_fn(service_name, staging_key=key)
        return True
    return False


def stage_or_resume_candidate_route(
    *,
    plan: PreflightServicePlan,
    verified_release: VerifiedSuiteRelease,
    next_gen: int,
    candidate_workload_id: str,
    prior_lkg: LastKnownGood | None,
    resuming_cp: CutoverCheckpoint | None,
    state: ReconcileState,
    gateway: GatewayRouteAdapter,
    persist_state: Callable[[], None],
    recovered_any: bool,
) -> tuple[str | None, str, ServiceReconcileOutcome | None]:
    """Persist a durable staging_pending checkpoint BEFORE staging so lost responses remain tracked."""
    service_name = plan.service_name
    machine = plan.machine
    external_exposure = copy.deepcopy(plan.external_exposure)
    if resuming_cp is not None:
        staging_key = resuming_cp.staging_key or resuming_cp.candidate_route_id
    else:
        staging_key = candidate_staging_key(
            service_name,
            generation=next_gen,
            desired_digest=plan.desired_digest,
        )
        pending_cp = CutoverCheckpoint(
            service_name=service_name,
            phase="staging_pending",
            machine=machine,
            generation=next_gen,
            candidate_workload_id=candidate_workload_id,
            candidate_route_id=staging_key,
            staging_key=staging_key,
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
            predecessor_generation=prior_lkg.generation if prior_lkg is not None else None,
            predecessor_machine=prior_lkg.machine if prior_lkg is not None else None,
            predecessor_workload_id=(prior_lkg.workload_id or None) if prior_lkg is not None else None,
            predecessor_stack_id=prior_lkg.stack_id if prior_lkg is not None else None,
            predecessor_route_id=prior_lkg.serving_route_id if prior_lkg is not None else None,
            external_exposure=external_exposure,
        )
        state.active_cutovers[service_name] = pending_cp
        persist_state()

    candidate_spec = CandidateRouteSpec(
        service_name=service_name,
        machine=machine,
        slot=plan.slot,
        path_prefix=plan.path_prefix,
        generation=next_gen,
        image=plan.image,
        vault_grants=plan.vault_grants,
        candidate_only=True,
        workload_id=candidate_workload_id,
        external_exposure=external_exposure,
        staging_key=staging_key,
        secret_bindings=copy.deepcopy(plan.secret_bindings),
        credential_bindings=copy.deepcopy(plan.credential_bindings),
    )
    try:
        if resuming_cp is not None:
            existing_id = inspect_candidate_route_by_key(
                gateway,
                service_name=service_name,
                staging_key=staging_key,
            )
            if existing_id is not None:
                return existing_id, staging_key, None
        candidate_route_id = gateway.stage_candidate_route(candidate_spec)
    except (TimeoutError, KomodoTimeoutError):
        return (
            None,
            staging_key,
            ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="converge",
                status="gateway_timeout",
                generation=next_gen,
                image=plan.image,
                workload_id=candidate_workload_id,
                candidate_route_id=staging_key,
                recovered_from_unknown=recovered_any,
                resumed_from_phase="staging_pending" if resuming_cp is not None else None,
                reason="gateway-stage-candidate-timeout",
            ),
        )
    return candidate_route_id, staging_key, None


def unready_dependencies_for_service(
    plan: PreflightServicePlan,
    *,
    outcomes_by_service: Mapping[str, ServiceReconcileOutcome],
    state: ReconcileState,
    host_states: Mapping[str, str],
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
) -> tuple[str, ...]:
    """Return declared dependsOn prerequisites lacking a healthy serving workload."""
    if not plan.depends_on:
        return ()
    unready: list[str] = []
    for dep in plan.depends_on:
        dep_outcome = outcomes_by_service.get(dep)
        if dep_outcome is not None and dep_outcome.status in ("converged", "up_to_date"):
            continue
        dep_lkg = state.last_known_good.get(dep)
        if dep_lkg is None or host_states.get(dep_lkg.machine) != "reachable":
            unready.append(dep)
            continue
        dep_digest = dep_lkg.image.split("@", 1)[1] if "@" in dep_lkg.image else ""
        verdict = observe_live_serving_state(
            lkg=dep_lkg,
            expected_image_digest=dep_digest,
            resource=physical_resource_id(dep_lkg.machine, dep),
            gateway=gateway,
            komodo=komodo,
        )
        if not (verdict.authoritative and verdict.matches):
            unready.append(dep)
    return tuple(unready)


def build_converge_intended_effect(
    *,
    plan: PreflightServicePlan,
    verified_release: VerifiedSuiteRelease,
    resource: str,
    next_gen: int,
    candidate_workload_id: str,
    workload_slot: str,
    predecessor_workload_id: str | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, str], dict[str, Any]]:
    """Build compact, cryptographically config-bound NodeJournal intended-effect evidence."""
    external_exposure = copy.deepcopy(plan.external_exposure)
    secret_bindings = copy.deepcopy(plan.secret_bindings)
    credential_bindings = copy.deepcopy(plan.credential_bindings)
    state_custody: dict[str, Any] = {
        "mode": "fenced-handoff",
        "state_mount_path": "/state",
        "preserve_on_delete": True,
        "candidate_workload_id": candidate_workload_id,
        "predecessor_workload_id": predecessor_workload_id,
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
        "readiness_probe": copy.deepcopy(plan.readiness_probe),
        "external_exposure": external_exposure,
        "secret_bindings": secret_bindings,
        "credential_bindings": credential_bindings,
        "depends_on": list(plan.depends_on),
        "config_sha256": digest(plan.config),
        "config_mounts": list(CONFIG_MOUNTS),
        "volumes": list(plan.volumes),
        "resources": plan.resources,
        "state_mount_custody": state_custody,
        "disable_auto_update": True,
    }
    return intended_effect, state_custody, external_exposure, secret_bindings, credential_bindings


def validate_journal_evidence_bounds(
    evidence: Mapping[str, Any],
    *,
    label: str = "intended-effect",
) -> bytes:
    """Validate complete NodeJournal external-evidence canonical encoding, depth, and byte bounds."""
    encoded = canonical(evidence)
    if len(encoded) > MAX_EXTERNAL_EVIDENCE_BYTES:
        raise PlanError(
            f"{label} journal evidence exceeds {MAX_EXTERNAL_EVIDENCE_BYTES}-byte NodeJournal limit"
        )
    return encoded


def preflight_service_journal_evidence(
    plan: PreflightServicePlan,
    *,
    verified_release: VerifiedSuiteRelease,
) -> bytes:
    """Validate worst-case projected NodeJournal intended-effect bounds BEFORE any mutations."""
    resource = physical_resource_id(plan.machine, plan.service_name)
    # Worst-case bounded identifiers (128-char IDENTIFIERs & max int64 generation) guarantee
    # runtime evidence stays within NodeJournal's 65,536-byte limit across all generations.
    projected_effect, _, _, _, _ = build_converge_intended_effect(
        plan=plan,
        verified_release=verified_release,
        resource=resource,
        next_gen=(1 << 63) - 1,
        candidate_workload_id="w" * 128,
        workload_slot="slot-b",
        predecessor_workload_id="p" * 128,
    )
    return validate_journal_evidence_bounds(
        projected_effect,
        label=f"service '{plan.service_name}' intended-effect",
    )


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
    staging_key: str = "",
) -> tuple[CutoverCheckpoint, dict[str, Any], OperationIntent, KomodoConvergeRequest]:
    """Build checkpoint, intended-effect evidence, OperationIntent, and KomodoConvergeRequest."""
    (
        intended_effect,
        state_custody,
        external_exposure,
        secret_bindings,
        credential_bindings,
    ) = build_converge_intended_effect(
        plan=plan,
        verified_release=verified_release,
        resource=resource,
        next_gen=next_gen,
        candidate_workload_id=candidate_workload_id,
        workload_slot=workload_slot,
        predecessor_workload_id=(prior_lkg.workload_id or None) if prior_lkg is not None else None,
    )
    validate_journal_evidence_bounds(
        intended_effect,
        label=f"service '{plan.service_name}' intended-effect",
    )
    dep_digest = digest(intended_effect)
    operation_id = converge_operation_id(
        plan.service_name,
        generation=next_gen,
        deployment_digest=dep_digest,
    )
    checkpoint = CutoverCheckpoint(
        service_name=plan.service_name,
        phase="staged_candidate",
        machine=plan.machine,
        generation=next_gen,
        candidate_workload_id=candidate_workload_id,
        candidate_route_id=candidate_route_id,
        staging_key=staging_key,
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
        external_exposure=external_exposure,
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
        external_exposure=external_exposure,
        secret_bindings=secret_bindings,
        credential_bindings=credential_bindings,
        depends_on=plan.depends_on,
    )
    return checkpoint, intended_effect, intent, converge_req


def converge_candidate_with_journal(
    *,
    plan: PreflightServicePlan,
    verified_release: VerifiedSuiteRelease,
    resource: str,
    next_gen: int,
    candidate_workload_id: str,
    workload_slot: str,
    candidate_route_id: str,
    staging_key: str,
    prior_lkg: LastKnownGood | None,
    authority: str,
    principal: str,
    account: str,
    state: ReconcileState,
    journal: NodeJournal,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
    persist_state: Callable[[], None],
    teardown_failed: Callable[..., ServiceReconcileOutcome | None],
    recovered_any: bool,
) -> tuple[CutoverCheckpoint | None, ServiceReconcileOutcome | None]:
    """Step B: Journal full intended effect before Komodo mutation and persist converged checkpoint."""
    service_name = plan.service_name
    machine = plan.machine
    checkpoint, intended_effect, intent, converge_req = build_converge_bundle(
        plan=plan,
        verified_release=verified_release,
        resource=resource,
        next_gen=next_gen,
        candidate_workload_id=candidate_workload_id,
        workload_slot=workload_slot,
        candidate_route_id=candidate_route_id,
        prior_lkg=prior_lkg,
        authority=authority,
        principal=principal,
        account=account,
        staging_key=staging_key,
    )
    state.active_cutovers[service_name] = checkpoint
    persist_state()
    journal_accept_named_external(journal, intent, resource=resource)
    journal_retain_evidence(journal, intent, name="intended-effect", evidence=intended_effect)
    if not journal_begin_external(journal, intent):
        # Preserve any live candidate route owned by an in-flight duplicate intent in the shared journal.
        state.active_cutovers.pop(service_name, None)
        persist_state()
        return (
            None,
            ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="converge",
                status="refused_blind_retry",
                generation=next_gen,
                image=plan.image,
                workload_id=candidate_workload_id,
                candidate_route_id=candidate_route_id,
                recovered_from_unknown=recovered_any,
                reason="journal-forbids-blind-retry",
            ),
        )
    try:
        converge_res = komodo.converge_stack(converge_req)
        if not converge_res.auto_update_disabled:
            raise KomodoConvergeError("komodo-auto-update-not-disabled")
    except (KomodoTimeoutError, TimeoutError):
        return (
            None,
            ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="converge",
                status="komodo_timeout",
                generation=next_gen,
                image=plan.image,
                workload_id=candidate_workload_id,
                candidate_route_id=candidate_route_id,
                recovered_from_unknown=recovered_any,
                reason="komodo-converge-timeout-left-unknown-for-recovery",
            ),
        )
    except (KomodoConvergeError, PlanError) as exc:
        failed_receipt = build_terminal_receipt(
            intent,
            status="failed",
            sequence=3,
            result_ref=f"converge-failed-g{next_gen}",
        )
        journal.reconcile(intent, failed_receipt)
        teardown_blocker = teardown_failed(
            service_name=service_name,
            machine=machine,
            resource=resource,
            candidate_workload_id=candidate_workload_id,
            candidate_route_id=candidate_route_id,
            recovered_from_unknown=recovered_any,
        )
        if teardown_blocker is not None:
            return None, teardown_blocker
        return (
            None,
            ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="converge",
                status="rolled_back_candidate",
                generation=next_gen,
                image=plan.image,
                workload_id=candidate_workload_id,
                candidate_route_id=candidate_route_id,
                recovered_from_unknown=recovered_any,
                reason=str(exc) or "komodo-converge-failed",
            ),
        )

    converged_cp = CutoverCheckpoint(
        **{
            **checkpoint.as_dict(),
            "phase": "converged_candidate",
            "candidate_stack_id": converge_res.stack_id,
        }
    )
    state.active_cutovers[service_name] = converged_cp
    persist_state()
    succeeded_receipt = build_terminal_receipt(
        intent,
        status="succeeded",
        sequence=3,
        result_ref=converge_res.result_ref,
    )
    journal.reconcile(intent, succeeded_receipt)
    return converged_cp, None
