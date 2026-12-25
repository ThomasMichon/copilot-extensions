"""Declarative fleet controller reconciler with candidate-first staging and crash recovery."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from .admission_policy import load_or_compile_manifest, validate_compiled_manifest
from .node_journal import NodeJournal
from .planning import PlanError, identifier
from .reconciler_approvals import (
    EXPLICIT_APPROVALS_SCHEMA, EXPLICIT_APPROVALS_VERSION,
    ROLLBACK_APPROVAL_SCHEMA, ROLLBACK_APPROVAL_VERSION,
    OverrideCompatibilityEvidence, fallback_stack_id, parse_override_compatibility,
    sign_explicit_approval, sign_rollback_approval, validate_protocol_compatibility,
    verify_signed_approval, verify_signed_rollback_approval,
)
from .reconciler_journal import (
    LiveObservationCache, controller_lifecycle_lease,
    enforce_journal_state_binding, journal_inspect_named_external,
    physical_resource_id, receipt_to_dict, recover_prior_operation,
)
from .reconciler_models import (
    CUTOVER_PHASES, RECONCILE_REPORT_SCHEMA, RECONCILE_REPORT_VERSION,
    RECONCILE_STATE_SCHEMA, RECONCILE_STATE_VERSION,
    AdmissionTransitionResult, CandidateRouteSpec, CutoverCheckpoint,
    GatewayRouteAdapter, HostProbeAdapter, KomodoConvergeError,
    KomodoConvergenceAdapter, KomodoConvergeRequest, KomodoConvergeResult,
    KomodoTimeoutError, LastKnownGood, LiveGatewayRouteState, LiveKomodoState,
    PendingRetirement, ReadinessCheckResult, ReconcileReport, ReconcileState,
    ReleaseFloor, ServiceReconcileOutcome, admit_manifest_transition,
)
from .reconciler_ops import (
    PreflightServicePlan, advance_release_floor,
    check_release_floor, classify_host_states, complete_cutover_from_checkpoint,
    next_candidate_identity, preflight_service, process_pending_retirements,
    reconcile_deletion, recover_cross_machine_checkpoint, recover_pending_activations,
    recover_staged_candidate_checkpoint, resolve_stale_checkpoint,
    teardown_failed_candidate, topological_service_order, verify_and_cutover,
)
from .reconciler_staging import (
    converge_candidate_with_journal,
    resolve_admission_baseline,
    stage_or_resume_candidate_route,
    unready_dependencies_for_service,
)
from .suite_release import VerifiedSuiteRelease, resolve_locked_release

__all__ = [
    "CUTOVER_PHASES", "EXPLICIT_APPROVALS_SCHEMA", "EXPLICIT_APPROVALS_VERSION",
    "RECONCILE_REPORT_SCHEMA", "RECONCILE_REPORT_VERSION", "RECONCILE_STATE_SCHEMA",
    "RECONCILE_STATE_VERSION", "ROLLBACK_APPROVAL_SCHEMA", "ROLLBACK_APPROVAL_VERSION",
    "AdmissionTransitionResult", "CandidateRouteSpec", "CutoverCheckpoint",
    "GatewayRouteAdapter", "HostProbeAdapter", "KomodoConvergeError",
    "KomodoConvergenceAdapter", "KomodoConvergeRequest", "KomodoConvergeResult",
    "KomodoTimeoutError", "LastKnownGood", "LiveGatewayRouteState", "LiveKomodoState",
    "OverrideCompatibilityEvidence", "PendingRetirement", "ReadinessCheckResult",
    "ReconcileEngine", "ReconcileReport", "ReconcileState", "ReleaseFloor",
    "ServiceReconcileOutcome", "admit_manifest_transition", "reconcile_fleet",
    "sign_explicit_approval", "sign_rollback_approval", "verify_signed_approval",
    "verify_signed_rollback_approval",
]


class _AllReachableProbe:
    def is_reachable(self, machine: str) -> bool:
        return True


class ReconcileEngine:
    """Declarative fleet reconciler enforcing candidate-first staging and journaled convergence."""

    def __init__(
        self,
        *,
        gateway: GatewayRouteAdapter | None = None,
        komodo: KomodoConvergenceAdapter | None = None,
        journal_factory: Callable[[str], NodeJournal] | None = None,
        host_probe: HostProbeAdapter | None = None,
        authority: str = "fleet-controller",
        principal: str = "reconciler",
        account: str = "controller",
        state: ReconcileState | None = None,
        state_path: Path | None = None,
        lock_path: Path | None = None,
        lock_timeout_seconds: float = 0.0,
        observation_cache_ttl_seconds: float = 0.0,
        observation_cache_max_entries: int = 256,
        clock: Callable[[], float] | None = None,
    ) -> None:
        identifier(authority, "reconciler authority")
        identifier(principal, "reconciler principal")
        identifier(account, "reconciler account")
        self._gateway = gateway
        self._komodo = komodo
        self._journal_factory = journal_factory
        self._host_probe: HostProbeAdapter = host_probe if host_probe is not None else _AllReachableProbe()
        self._authority = authority
        self._principal = principal
        self._account = account
        self._state_path = state_path
        self._owns_state_path = state is None and state_path is not None
        self._lock_path = lock_path
        self._lock_timeout_seconds = max(0.0, float(lock_timeout_seconds))
        self._obs_cache = LiveObservationCache(
            ttl_seconds=observation_cache_ttl_seconds,
            max_entries=observation_cache_max_entries,
            clock=clock,
        )
        if state is not None:
            self.state = state
        elif state_path is not None:
            self.state = ReconcileState.load(state_path)
        else:
            self.state = ReconcileState()

    def invalidate_observation_cache(self, service_name: str | None = None) -> None:
        """Invalidate cached healthy live observations for one service or all services."""
        self._obs_cache.invalidate(service_name)

    def _resolve_lifecycle_lock_paths(
        self, *, dry_run: bool
    ) -> tuple[tuple[Path, ...], Path | None]:
        if dry_run:
            return ((), None)
        paths: set[Path] = set()
        binding_path: Path | None = None
        journal_dir = getattr(self._journal_factory, "journal_dir", None)
        if isinstance(journal_dir, (str, Path)):
            jdir = Path(journal_dir).resolve()
            paths.add(jdir / ".reconcile.lock")
            binding_path = jdir / ".controller-state-binding.json"
        if self._lock_path is not None:
            lpath = Path(self._lock_path).resolve()
            paths.add(lpath)
            if binding_path is None:
                binding_path = lpath.with_name(f".{lpath.name}.state-binding.json")
        if binding_path is None:
            raise PlanError(
                "live reconcile requires a journal_factory with a journal_dir attribute "
                "or an explicit shared lock_path"
            )
        if self._state_path is not None:
            target = Path(self._state_path).resolve()
            paths.add(target.with_name(f".{target.name}.reconcile.lock"))
        return (tuple(sorted(paths, key=lambda p: str(p))), binding_path)

    def _persist_state(self) -> None:
        if self._state_path is not None:
            self.state.save(self._state_path)

    def _require_live_adapters(
        self,
    ) -> tuple[GatewayRouteAdapter, KomodoConvergenceAdapter, Callable[[str], NodeJournal]]:
        if self._gateway is None or self._komodo is None or self._journal_factory is None:
            raise PlanError(
                "live reconcile execution requires explicitly wired GatewayRouteAdapter, "
                "KomodoConvergenceAdapter, and journal_factory"
            )
        if self._state_path is None:
            raise PlanError("live reconcile requires a durable state_path")
        return self._gateway, self._komodo, self._journal_factory

    def _complete_cutover_from_checkpoint(
        self,
        cp: CutoverCheckpoint,
        *,
        host_states: Mapping[str, str],
        verified_release: VerifiedSuiteRelease | None = None,
        approved_rollback: bool = False,
        resumed_from_phase: str | None = None,
        recovered_from_unknown: bool = False,
    ) -> ServiceReconcileOutcome:
        gateway, komodo, _ = self._require_live_adapters()
        self.invalidate_observation_cache(cp.service_name)
        return complete_cutover_from_checkpoint(
            cp, state=self.state, gateway=gateway, komodo=komodo,
            host_states=host_states, persist_state=self._persist_state,
            verified_release=verified_release, approved_rollback=approved_rollback,
            resumed_from_phase=resumed_from_phase, recovered_from_unknown=recovered_from_unknown,
        )

    def _teardown_failed_candidate(
        self,
        *,
        service_name: str,
        machine: str,
        resource: str,
        candidate_workload_id: str,
        candidate_route_id: str,
        stack_id: str | None = None,
        stop_workload: bool = True,
        recovered_from_unknown: bool = False,
    ) -> ServiceReconcileOutcome | None:
        gateway, komodo, _ = self._require_live_adapters()
        self.invalidate_observation_cache(service_name)
        return teardown_failed_candidate(
            state=self.state,
            gateway=gateway,
            komodo=komodo,
            persist_state=self._persist_state,
            service_name=service_name,
            machine=machine,
            resource=resource,
            candidate_workload_id=candidate_workload_id,
            candidate_route_id=candidate_route_id,
            stack_id=stack_id,
            stop_workload=stop_workload,
            recovered_from_unknown=recovered_from_unknown,
        )

    def _reconcile_service(
        self,
        plan: PreflightServicePlan,
        *,
        verified_release: VerifiedSuiteRelease,
        approved_rollback: bool,
        host_states: Mapping[str, str],
        dry_run: bool,
        recheck_release_floor: Callable[[], bool] | None = None,
        unready_dependencies: tuple[str, ...] = (),
    ) -> ServiceReconcileOutcome:
        service_name = plan.service_name
        machine = plan.machine
        if host_states.get(machine) != "reachable":
            return ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="converge",
                status="unknown",
                image=plan.image,
                volumes_preserved=True,
                volumes_deleted=False,
                reason="host-unreachable",
            )

        lkg = self.state.last_known_good.get(service_name)
        active_cp = self.state.active_cutovers.get(service_name)

        if dry_run:
            if (
                active_cp is None
                and lkg is not None
                and lkg.machine == machine
                and lkg.deployment_digest == plan.desired_digest
            ):
                return ServiceReconcileOutcome(
                    service_name=service_name,
                    machine=machine,
                    action="noop",
                    status="up_to_date",
                    generation=lkg.generation,
                    image=lkg.image,
                    workload_id=lkg.workload_id,
                    serving_route_id=lkg.serving_route_id,
                    volumes_preserved=True,
                    volumes_deleted=False,
                )
            return ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="converge",
                status="planned",
                image=plan.image,
                volumes_preserved=True,
                volumes_deleted=False,
            )

        gateway, komodo, journal_factory = self._require_live_adapters()
        resource = physical_resource_id(machine, service_name)
        journal = journal_factory(machine)

        # Resume post-flip cutover FIRST (never re-deploy or duplicate-flip after serving flip!).
        if active_cp is not None and active_cp.phase in ("flipped_serving", "drained_predecessor"):
            resumed = self._complete_cutover_from_checkpoint(
                active_cp,
                host_states=host_states,
                verified_release=verified_release,
                approved_rollback=approved_rollback,
                resumed_from_phase=active_cp.phase,
            )
            if active_cp.desired_digest == plan.desired_digest or resumed.status != "converged":
                return resumed
            if recheck_release_floor is not None:
                approved_rollback = recheck_release_floor() or approved_rollback
            # Refresh LKG/active_cp if desired spec moved forward after completing prior flip.
            lkg = self.state.last_known_good.get(service_name)
            active_cp = self.state.active_cutovers.get(service_name)

        # Recover any stale checkpoint on a DIFFERENT machine FIRST before touching destination!
        cp_prior_gen = 0
        cp_recovered = False
        if active_cp is not None and active_cp.machine != machine:
            cp_prior_gen, cp_recovered, cp_blocker = recover_cross_machine_checkpoint(
                active_cp,
                plan_image=plan.image,
                state=self.state,
                gateway=gateway,
                komodo=komodo,
                journal_factory=journal_factory,
                host_states=host_states,
                persist_state=self._persist_state,
                invalidate_cache=self.invalidate_observation_cache,
                verified_release=verified_release,
                approved_rollback=approved_rollback,
            )
            if cp_blocker is not None:
                return cp_blocker
            if recheck_release_floor is not None:
                approved_rollback = recheck_release_floor() or approved_rollback
            lkg = self.state.last_known_good.get(service_name)
            active_cp = self.state.active_cutovers.get(service_name)

        # Gate live no-op on current matching healthy Komodo + Gateway observation & settled journal.
        if (
            active_cp is None
            and lkg is not None
            and lkg.machine == machine
            and lkg.deployment_digest == plan.desired_digest
        ):
            prior_receipt = journal_inspect_named_external(journal, resource=resource)
            settled = (
                prior_receipt is None
                or str(receipt_to_dict(prior_receipt)["status"]) in ("succeeded", "failed")
            )
            if settled:
                noop_outcome = self._obs_cache.check_noop(
                    lkg=lkg,
                    expected_image_digest=plan.image_digest,
                    resource=resource,
                    gateway=gateway,
                    komodo=komodo,
                )
                if noop_outcome is not None:
                    return noop_outcome

        # Enforce dependsOn readiness BEFORE deploying or staging dependents.
        if unready_dependencies:
            return ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="converge",
                status="deferred_dependency",
                image=plan.image,
                volumes_preserved=True,
                volumes_deleted=False,
                reason=f"unready-dependencies:{','.join(unready_dependencies)}",
            )

        # Recover any unsettled prior OperationIntent on destination BEFORE staging or retrying.
        rec = recover_prior_operation(
            journal, komodo, resource=resource, machine=machine, service_name=service_name
        )
        if rec.blocker is not None:
            return ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="converge",
                status="recovery_pending",
                generation=rec.prior_generation,
                image=plan.image,
                recovered_from_unknown=rec.recovered_from_unknown or cp_recovered,
                reason=rec.blocker,
            )

        # Resume pre-flip checkpoint if desired spec still matches and teardown is not pending.
        resuming_staging_cp: CutoverCheckpoint | None = None
        if (
            active_cp is not None
            and not active_cp.teardown_pending
            and active_cp.desired_digest == plan.desired_digest
        ):
            if active_cp.phase == "verified_candidate":
                return self._complete_cutover_from_checkpoint(
                    active_cp,
                    host_states=host_states,
                    verified_release=verified_release,
                    approved_rollback=approved_rollback,
                    resumed_from_phase="verified_candidate",
                    recovered_from_unknown=rec.recovered_from_unknown,
                )
            if active_cp.phase == "converged_candidate" and active_cp.candidate_stack_id:
                return self._verify_and_cutover(
                    active_cp,
                    resource=resource,
                    host_states=host_states,
                    verified_release=verified_release,
                    approved_rollback=approved_rollback,
                    resumed_from_phase="converged_candidate",
                    recovered_from_unknown=rec.recovered_from_unknown,
                )
            if active_cp.phase == "staged_candidate":
                converged_cp, staged_blocker = recover_staged_candidate_checkpoint(
                    active_cp,
                    rec=rec,
                    resource=resource,
                    komodo=komodo,
                    state=self.state,
                    persist_state=self._persist_state,
                )
                if staged_blocker is not None:
                    return staged_blocker
                if converged_cp is not None:
                    return self._verify_and_cutover(
                        converged_cp,
                        resource=resource,
                        host_states=host_states,
                        verified_release=verified_release,
                        approved_rollback=approved_rollback,
                        resumed_from_phase="staged_candidate",
                        recovered_from_unknown=(
                            rec.recovered_from_unknown or rec.settled_status == "succeeded"
                        ),
                    )
            if active_cp.phase == "staging_pending":
                resuming_staging_cp = active_cp

        # Clean up any stale unflipped candidate checkpoint (or promote if already serving!).
        if active_cp is not None and resuming_staging_cp is None:
            blocker = resolve_stale_checkpoint(
                active_cp,
                cp_rec=rec,
                state=self.state,
                gateway=gateway,
                komodo=komodo,
                host_states=host_states,
                persist_state=self._persist_state,
                invalidate_cache=self.invalidate_observation_cache,
                verified_release=verified_release,
                approved_rollback=approved_rollback,
            )
            if blocker is not None:
                return blocker
            if recheck_release_floor is not None:
                approved_rollback = recheck_release_floor() or approved_rollback
            cp_prior_gen = max(cp_prior_gen, active_cp.generation)
            lkg = self.state.last_known_good.get(service_name)
            active_cp = self.state.active_cutovers.get(service_name)

        self.invalidate_observation_cache(service_name)
        recovered_any = rec.recovered_from_unknown or cp_recovered
        if resuming_staging_cp is not None:
            next_gen = resuming_staging_cp.generation
            candidate_workload_id = resuming_staging_cp.candidate_workload_id
            workload_slot = "slot-b" if candidate_workload_id.endswith("-slot-b") else "slot-a"
        else:
            pending_gen = max(
                (item.generation or 0 for item in self.state.pending_retirements if item.service_name == service_name),
                default=0,
            )
            next_gen = max(rec.prior_generation, lkg.generation if lkg else 0, cp_prior_gen, pending_gen) + 1
            candidate_workload_id, workload_slot = next_candidate_identity(
                service_name, next_gen=next_gen, prior_lkg=lkg
            )

        # Step A (AF-06): Check observed-state capacity BEFORE any Gateway/Komodo effects.
        projected_lkg = LastKnownGood(
            service_name=service_name,
            machine=machine,
            generation=next_gen,
            image=plan.image,
            stack_id=fallback_stack_id(candidate_workload_id),
            serving_route_id=f"serving-{service_name}-g{next_gen}",
            slot=plan.slot,
            path_prefix=plan.path_prefix,
            state_schema_version=plan.state_schema,
            workload_id=candidate_workload_id,
            deployment_digest=plan.desired_digest,
            suite_release_sha256=verified_release.document_sha256,
            converge_digest=plan.desired_digest,
            external_exposure=copy.deepcopy(plan.external_exposure),
        )
        if not self.state.can_accept_observed_service(
            service_name, lkg=projected_lkg, require_cutover_slot=True
        ):
            return ServiceReconcileOutcome(
                service_name=service_name,
                machine=machine,
                action="converge",
                status="recovery_pending",
                generation=next_gen,
                image=plan.image,
                workload_id=candidate_workload_id,
                recovered_from_unknown=recovered_any,
                reason="observed-state-capacity-full",
            )

        # Step A (AF-06): Persist deterministic staging key BEFORE staging candidate Gateway route.
        candidate_route_id, staging_key, stage_blocker = stage_or_resume_candidate_route(
            plan=plan,
            verified_release=verified_release,
            next_gen=next_gen,
            candidate_workload_id=candidate_workload_id,
            prior_lkg=lkg,
            resuming_cp=resuming_staging_cp,
            state=self.state,
            gateway=gateway,
            persist_state=self._persist_state,
            recovered_any=recovered_any,
        )
        if stage_blocker is not None:
            return stage_blocker
        assert candidate_route_id is not None

        # Step B: Journal FULL intended effect BEFORE mutating Komodo; serialize per physical resource.
        converged_cp, converge_outcome = converge_candidate_with_journal(
            plan=plan,
            verified_release=verified_release,
            resource=resource,
            next_gen=next_gen,
            candidate_workload_id=candidate_workload_id,
            workload_slot=workload_slot,
            candidate_route_id=candidate_route_id,
            staging_key=staging_key,
            prior_lkg=lkg,
            authority=self._authority,
            principal=self._principal,
            account=self._account,
            state=self.state,
            journal=journal,
            gateway=gateway,
            komodo=komodo,
            persist_state=self._persist_state,
            teardown_failed=self._teardown_failed_candidate,
            recovered_any=recovered_any,
        )
        if converge_outcome is not None:
            return converge_outcome
        assert converged_cp is not None

        return self._verify_and_cutover(
            converged_cp,
            resource=resource,
            host_states=host_states,
            verified_release=verified_release,
            approved_rollback=approved_rollback,
            recovered_from_unknown=recovered_any,
        )

    def _verify_and_cutover(
        self,
        cp: CutoverCheckpoint,
        *,
        resource: str,
        host_states: Mapping[str, str],
        verified_release: VerifiedSuiteRelease | None = None,
        approved_rollback: bool = False,
        resumed_from_phase: str | None = None,
        recovered_from_unknown: bool = False,
    ) -> ServiceReconcileOutcome:
        gateway, komodo, _ = self._require_live_adapters()
        return verify_and_cutover(
            cp,
            resource=resource,
            state=self.state,
            gateway=gateway,
            komodo=komodo,
            host_states=host_states,
            persist_state=self._persist_state,
            invalidate_cache=self.invalidate_observation_cache,
            verified_release=verified_release,
            approved_rollback=approved_rollback,
            resumed_from_phase=resumed_from_phase,
            recovered_from_unknown=recovered_from_unknown,
        )

    def reconcile(
        self,
        *,
        candidate_manifest: Mapping[str, Any] | str | bytes,
        suite_release: object,
        suite_release_lock: object,
        trusted_public_keys: Mapping[str, str | bytes],
        source_revision: str,
        previous_manifest: Mapping[str, Any] | str | bytes | None = None,
        source_dirty: bool = False,
        explicit_approvals: Mapping[str, object] | None = None,
        trusted_approver_keys: Mapping[str, str | bytes] | None = None,
        rollback_approval: Mapping[str, object] | None = None,
        override_compatibility: Mapping[str, Any] | None = None,
        detached_signature: Mapping[str, object] | None = None,
        dry_run: bool = False,
    ) -> ReconcileReport:
        """Run one full fail-closed reconciliation cycle."""
        # 0. Fail closed immediately for live runs without explicitly wired control-plane adapters.
        if not dry_run:
            self._require_live_adapters()

        lock_paths, binding_path = self._resolve_lifecycle_lock_paths(dry_run=dry_run)
        with ExitStack() as stack:
            for lock_path in lock_paths:
                stack.enter_context(
                    controller_lifecycle_lease(lock_path, timeout_seconds=self._lock_timeout_seconds)
                )
            if not dry_run and binding_path is not None:
                enforce_journal_state_binding(binding_path, self._state_path)
            if not dry_run and self._state_path is not None and (
                self._owns_state_path or Path(self._state_path).exists()
            ):
                loaded_state = ReconcileState.load(self._state_path)
                if loaded_state.as_dict() != self.state.as_dict():
                    self.invalidate_observation_cache()
                self.state = loaded_state
            return self._reconcile_locked(
                candidate_manifest=candidate_manifest,
                suite_release=suite_release,
                suite_release_lock=suite_release_lock,
                trusted_public_keys=trusted_public_keys,
                source_revision=source_revision,
                previous_manifest=previous_manifest,
                source_dirty=source_dirty,
                explicit_approvals=explicit_approvals,
                trusted_approver_keys=trusted_approver_keys,
                rollback_approval=rollback_approval,
                override_compatibility=override_compatibility,
                detached_signature=detached_signature,
                dry_run=dry_run,
            )

    def _reconcile_locked(
        self,
        *,
        candidate_manifest: Mapping[str, Any] | str | bytes,
        suite_release: object,
        suite_release_lock: object,
        trusted_public_keys: Mapping[str, str | bytes],
        source_revision: str,
        previous_manifest: Mapping[str, Any] | str | bytes | None,
        source_dirty: bool,
        explicit_approvals: Mapping[str, object] | None,
        trusted_approver_keys: Mapping[str, str | bytes] | None,
        rollback_approval: Mapping[str, object] | None,
        override_compatibility: Mapping[str, Any] | None,
        detached_signature: Mapping[str, object] | None,
        dry_run: bool,
    ) -> ReconcileReport:

        compiled_candidate: dict[str, Any] = validate_compiled_manifest(
            load_or_compile_manifest(candidate_manifest)
            if isinstance(candidate_manifest, (str, bytes))
            else dict(candidate_manifest),
            "candidate",
        )
        compiled_previous: dict[str, Any] | None = (
            None
            if previous_manifest is None
            else validate_compiled_manifest(
                load_or_compile_manifest(previous_manifest)
                if isinstance(previous_manifest, (str, bytes))
                else dict(previous_manifest),
                "previous",
            )
        )

        # 0b. Validate or derive admission baseline against durable admitted_manifest_digest.
        compiled_previous = resolve_admission_baseline(
            state=self.state,
            compiled_previous=compiled_previous,
            dry_run=dry_run,
        )

        approver_keys = (
            trusted_approver_keys if trusted_approver_keys is not None else trusted_public_keys
        )

        # 1. Admission check FIRST (with Ed25519-signed approval verification when elevated).
        admission = admit_manifest_transition(
            compiled_previous,
            compiled_candidate,
            source_revision=source_revision,
            source_dirty=source_dirty,
            explicit_approvals=explicit_approvals,
            trusted_approver_keys=approver_keys,
        )

        # 2. Verify signed suite-release.json against suite-release.lock.json & exact releaseLock sha256.
        expected_lock = str(compiled_candidate["fleet"]["release_lock"])
        verified_release = resolve_locked_release(
            suite_release,
            suite_release_lock,
            trusted_public_keys=trusted_public_keys,
            expected_release_lock=expected_lock,
            detached_signature=detached_signature,
        )

        # 3. Enforce persisted monotonic release floor (rejecting unapproved downgrades/rollbacks).
        approved_rollback = check_release_floor(
            self.state,
            verified_release,
            source_revision=admission.decision.source_revision,
            rollback_approval=rollback_approval,
            trusted_approver_keys=approver_keys,
        )

        fleet_name = str(compiled_candidate["fleet"]["name"])
        candidate_digest = str(compiled_candidate["canonical_digest"])

        # 3b. Fail closed on unsupported PersistentContainer deltas BEFORE admission-blocked
        # returns, baseline advance, or any Gateway/Komodo mutation or deletion.
        cand_containers: dict[str, Any] = dict(compiled_candidate.get("persistent_containers") or {})
        prev_containers: dict[str, Any] = (
            dict(compiled_previous.get("persistent_containers") or {})
            if compiled_previous is not None
            else {}
        )
        if (compiled_previous is None and cand_containers) or cand_containers != prev_containers:
            raise PlanError(
                "PersistentContainer reconciliation is not yet supported; "
                "remove unsupported PersistentContainer deltas before reconciling"
            )

        if not admission.admitted:
            reasons = sorted({code for item in admission.unapproved_items for code in item.reasons})
            return ReconcileReport(
                status="blocked_admission",
                fleet_name=fleet_name,
                release_id=verified_release.release_id,
                release_sha256=verified_release.document_sha256,
                release_floor_sha256=(
                    self.state.release_floor.suite_release_sha256
                    if self.state.release_floor is not None
                    else None
                ),
                source_revision=admission.decision.source_revision,
                candidate_digest=candidate_digest,
                dry_run=dry_run,
                admission_status=admission.decision.status,
                host_states={},
                outcomes=(),
                last_known_good=self.state.as_dict(),
                reason=",".join(reasons) if reasons else "requires-explicit-approval",
            )

        # 4. Preflight ALL desired services & digest-bound overrides BEFORE ANY mutation or deletion!
        cand_services: dict[str, Any] = dict(compiled_candidate["service_deployments"])
        parsed_overrides = parse_override_compatibility(override_compatibility)
        preflight_plans: dict[str, PreflightServicePlan] = {}
        for svc_name in topological_service_order(cand_services):
            preflight_plans[svc_name] = preflight_service(
                svc_name,
                cand_services[svc_name],
                verified_release=verified_release,
                override_compat=parsed_overrides,
            )
        validate_protocol_compatibility(preflight_plans)

        # 5. Classify host reachability (unreachable -> unknown, never absent).
        host_states = classify_host_states(
            compiled_candidate=compiled_candidate,
            compiled_previous=compiled_previous,
            state=self.state,
            host_probe=self._host_probe,
        )

        # 5b. Recover ALL pending activations & re-check floor BEFORE any deletion or deployment!
        pre_recovered_outcomes: dict[str, ServiceReconcileOutcome] = {}
        if not dry_run and self.state.active_cutovers:
            gateway, komodo, _ = self._require_live_adapters()
            approved_rollback, pre_recovered_outcomes = recover_pending_activations(
                state=self.state,
                gateway=gateway,
                komodo=komodo,
                host_states=host_states,
                persist_state=self._persist_state,
                invalidate_cache=self.invalidate_observation_cache,
                preflight_plans=preflight_plans,
                verified_release=verified_release,
                source_revision=admission.decision.source_revision,
                rollback_approval=rollback_approval,
                trusted_approver_keys=approver_keys,
                approved_rollback=approved_rollback,
            )

        # 5c. Durably record admitted manifest baseline AFTER admission/release/floor/preflight
        # checks pass and BEFORE any live deletions or service mutations begin.
        if not dry_run and (
            self.state.admitted_manifest_digest != candidate_digest
            or self.state.admitted_manifest is None
        ):
            self.state.admitted_manifest_digest = candidate_digest
            self.state.admitted_manifest = copy.deepcopy(compiled_candidate)
            self._persist_state()

        outcomes: list[ServiceReconcileOutcome] = []

        # 6. Handle manifest deletions from durable observed state under the same NodeJournal fence.
        prev_services: dict[str, Any] = (
            dict(compiled_previous["service_deployments"])
            if compiled_previous is not None
            else {}
        )
        removed_names = sorted(
            (set(prev_services) | set(self.state.last_known_good) | set(self.state.active_cutovers))
            - set(cand_services)
        )
        for svc_name in removed_names:
            if svc_name in pre_recovered_outcomes:
                outcomes.append(pre_recovered_outcomes[svc_name])
                continue
            self.invalidate_observation_cache(svc_name)
            try:
                del_outcome = reconcile_deletion(
                    svc_name,
                    state=self.state,
                    prev_service=prev_services.get(svc_name),
                    host_states=host_states,
                    dry_run=dry_run,
                    authority=self._authority,
                    principal=self._principal,
                    account=self._account,
                    gateway=self._gateway,
                    komodo=self._komodo,
                    journal_factory=self._journal_factory,
                    persist_state=self._persist_state,
                )
            except (KomodoTimeoutError, TimeoutError):
                del_lkg = self.state.last_known_good.get(svc_name)
                del_cp = self.state.active_cutovers.get(svc_name)
                del_machine = (
                    del_lkg.machine
                    if del_lkg is not None
                    else (del_cp.machine if del_cp is not None else "unknown")
                )
                del_outcome = ServiceReconcileOutcome(
                    service_name=svc_name,
                    machine=del_machine,
                    action="delete",
                    status="recovery_pending",
                    workload_id=del_lkg.workload_id if del_lkg else (del_cp.candidate_workload_id if del_cp else None),
                    recovered_from_unknown=True,
                    volumes_preserved=True,
                    volumes_deleted=False,
                    reason="komodo-readback-timeout-fence-kept-unknown",
                )
            outcomes.append(del_outcome)

        # 6b. Retry any deferred predecessor retirements whose hosts are now reachable.
        if not dry_run and self.state.pending_retirements:
            gateway, komodo, _ = self._require_live_adapters()
            process_pending_retirements(
                state=self.state,
                komodo=komodo,
                host_states=host_states,
                persist_state=self._persist_state,
                gateway=gateway,
            )

        # 7. Converge declared services in dependency order with independent failure domains.
        def _recheck_release_floor() -> bool:
            nonlocal approved_rollback
            if check_release_floor(
                self.state,
                verified_release,
                source_revision=admission.decision.source_revision,
                rollback_approval=rollback_approval,
                trusted_approver_keys=approver_keys,
            ):
                approved_rollback = True
            return approved_rollback

        outcomes_by_service: dict[str, ServiceReconcileOutcome] = {}
        for svc_name in topological_service_order(cand_services):
            if svc_name in pre_recovered_outcomes:
                svc_outcome = pre_recovered_outcomes[svc_name]
                outcomes_by_service[svc_name] = svc_outcome
                outcomes.append(svc_outcome)
                continue
            plan = preflight_plans[svc_name]
            unready_deps: tuple[str, ...] = ()
            if not dry_run and plan.depends_on:
                gw_live, komodo_live, _ = self._require_live_adapters()
                unready_deps = unready_dependencies_for_service(
                    plan,
                    outcomes_by_service=outcomes_by_service,
                    state=self.state,
                    host_states=host_states,
                    gateway=gw_live,
                    komodo=komodo_live,
                )
            try:
                svc_outcome = self._reconcile_service(
                    plan,
                    verified_release=verified_release,
                    approved_rollback=approved_rollback,
                    host_states=host_states,
                    dry_run=dry_run,
                    recheck_release_floor=_recheck_release_floor,
                    unready_dependencies=unready_deps,
                )
            except (KomodoTimeoutError, TimeoutError):
                svc_outcome = ServiceReconcileOutcome(
                    service_name=plan.service_name,
                    machine=plan.machine,
                    action="converge",
                    status="recovery_pending",
                    image=plan.image,
                    recovered_from_unknown=True,
                    volumes_preserved=True,
                    volumes_deleted=False,
                    reason="komodo-readback-timeout",
                )
            outcomes_by_service[svc_name] = svc_outcome
            outcomes.append(svc_outcome)

        bad_statuses = {
            "rolled_back_candidate", "komodo_timeout", "readiness_timeout",
            "gateway_timeout", "recovery_pending", "refused_blind_retry",
            "deferred_dependency",
        }
        has_failure = any(item.status in bad_statuses for item in outcomes)
        has_unknown = any(item.status == "unknown" for item in outcomes)
        if dry_run:
            overall = "dry_run_ok"
        elif has_failure:
            overall = "partial_failure"
        elif has_unknown:
            overall = "converged_with_unknown_hosts"
        else:
            overall = "converged"

        if not dry_run and (
            overall in ("converged", "converged_with_unknown_hosts")
            or any(item.status == "converged" for item in outcomes)
        ):
            if advance_release_floor(
                self.state, verified_release, approved_rollback=approved_rollback
            ):
                self._persist_state()

        return ReconcileReport(
            status=overall,
            fleet_name=fleet_name,
            release_id=verified_release.release_id,
            release_sha256=verified_release.document_sha256,
            release_floor_sha256=(
                self.state.release_floor.suite_release_sha256
                if self.state.release_floor is not None
                else None
            ),
            source_revision=admission.decision.source_revision,
            candidate_digest=candidate_digest,
            dry_run=dry_run,
            admission_status=(
                "admitted_explicit"
                if admission.approved_explicitly
                else admission.decision.status
            ),
            host_states=host_states,
            outcomes=tuple(outcomes),
            last_known_good=self.state.as_dict(),
        )


def reconcile_fleet(
    *,
    candidate_manifest: Mapping[str, Any] | str | bytes,
    suite_release: object,
    suite_release_lock: object,
    trusted_public_keys: Mapping[str, str | bytes],
    source_revision: str,
    gateway: GatewayRouteAdapter | None = None,
    komodo: KomodoConvergenceAdapter | None = None,
    journal_factory: Callable[[str], NodeJournal] | None = None,
    previous_manifest: Mapping[str, Any] | str | bytes | None = None,
    host_probe: HostProbeAdapter | None = None,
    source_dirty: bool = False,
    explicit_approvals: Mapping[str, object] | None = None,
    trusted_approver_keys: Mapping[str, str | bytes] | None = None,
    rollback_approval: Mapping[str, object] | None = None,
    override_compatibility: Mapping[str, Any] | None = None,
    detached_signature: Mapping[str, object] | None = None,
    state: ReconcileState | None = None,
    state_path: Path | None = None,
    dry_run: bool = False,
    authority: str = "fleet-controller",
    principal: str = "reconciler",
    account: str = "controller",
) -> ReconcileReport:
    """Convenience entry point running one ReconcileEngine cycle."""
    return ReconcileEngine(
        gateway=gateway, komodo=komodo, journal_factory=journal_factory,
        host_probe=host_probe, authority=authority, principal=principal,
        account=account, state=state, state_path=state_path,
    ).reconcile(
        candidate_manifest=candidate_manifest, suite_release=suite_release,
        suite_release_lock=suite_release_lock, trusted_public_keys=trusted_public_keys,
        source_revision=source_revision, previous_manifest=previous_manifest,
        source_dirty=source_dirty, explicit_approvals=explicit_approvals,
        trusted_approver_keys=trusted_approver_keys, rollback_approval=rollback_approval,
        override_compatibility=override_compatibility, detached_signature=detached_signature,
        dry_run=dry_run,
    )
