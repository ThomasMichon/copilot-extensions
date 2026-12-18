"""Declarative fleet controller reconciler with candidate-first staging and crash recovery."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .admission_policy import load_or_compile_manifest
from .node_journal import NodeJournal
from .planning import PlanError, identifier
from .reconciler_approvals import (
    EXPLICIT_APPROVALS_SCHEMA, EXPLICIT_APPROVALS_VERSION,
    ROLLBACK_APPROVAL_SCHEMA, ROLLBACK_APPROVAL_VERSION,
    OverrideCompatibilityEvidence, parse_override_compatibility,
    sign_explicit_approval, sign_rollback_approval,
    verify_signed_approval, verify_signed_rollback_approval,
)
from .reconciler_journal import (
    LiveObservationCache, build_terminal_receipt, controller_lifecycle_lease,
    journal_accept_named_external, journal_begin_external,
    journal_inspect_named_external, journal_retain_evidence,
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
    PreflightServicePlan, advance_release_floor, build_converge_bundle,
    check_release_floor, complete_cutover_from_checkpoint, next_candidate_identity,
    preflight_service, process_pending_retirements, reconcile_deletion,
    recover_cross_machine_checkpoint, recover_staged_candidate_checkpoint,
    resolve_stale_checkpoint, teardown_failed_candidate, topological_service_order,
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

    def _resolve_lifecycle_lock_path(self, *, dry_run: bool) -> Path | None:
        if dry_run:
            return None
        if self._lock_path is not None:
            return self._lock_path
        if self._state_path is not None:
            target = Path(self._state_path).resolve()
            return target.with_name(f".{target.name}.reconcile.lock")
        journal_dir = getattr(self._journal_factory, "journal_dir", None)
        if isinstance(journal_dir, (str, Path)):
            return Path(journal_dir).resolve() / ".reconcile.lock"
        return None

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
            cp,
            state=self.state,
            gateway=gateway,
            komodo=komodo,
            host_states=host_states,
            persist_state=self._persist_state,
            verified_release=verified_release,
            approved_rollback=approved_rollback,
            resumed_from_phase=resumed_from_phase,
            recovered_from_unknown=recovered_from_unknown,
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

        # Clean up any stale unflipped candidate checkpoint (or promote if already serving!).
        if active_cp is not None:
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
        next_gen = max(rec.prior_generation, lkg.generation if lkg is not None else 0, cp_prior_gen) + 1
        candidate_workload_id, workload_slot = next_candidate_identity(
            service_name, next_gen=next_gen, prior_lkg=lkg
        )

        # Step A (AF-06): Stage candidate-only Gateway route + scoped Vault grants FIRST.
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
        )
        candidate_route_id = gateway.stage_candidate_route(candidate_spec)

        # Step B: Journal FULL intended effect BEFORE mutating Komodo; serialize per physical resource.
        checkpoint, intended_effect, intent, converge_req = build_converge_bundle(
            plan=plan,
            verified_release=verified_release,
            resource=resource,
            next_gen=next_gen,
            candidate_workload_id=candidate_workload_id,
            workload_slot=workload_slot,
            candidate_route_id=candidate_route_id,
            prior_lkg=lkg,
            authority=self._authority,
            principal=self._principal,
            account=self._account,
        )
        self.state.active_cutovers[service_name] = checkpoint
        self._persist_state()
        journal_accept_named_external(journal, intent, resource=resource)
        journal_retain_evidence(journal, intent, name="intended-effect", evidence=intended_effect)
        if not journal_begin_external(journal, intent):
            gateway.remove_candidate_route(service_name, candidate_route_id=candidate_route_id)
            self.state.active_cutovers.pop(service_name, None)
            self._persist_state()
            return ServiceReconcileOutcome(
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
            )
        try:
            converge_res = komodo.converge_stack(converge_req)
            if not converge_res.auto_update_disabled:
                raise KomodoConvergeError("komodo-auto-update-not-disabled")
        except (KomodoTimeoutError, TimeoutError):
            # Retain UNKNOWN in NodeJournal, candidate-only route, and checkpoint so recovery can
            # resume readiness/cutover or explicitly retire this exact candidate on the next pass.
            return ServiceReconcileOutcome(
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
            )
        except (KomodoConvergeError, PlanError) as exc:
            failed_receipt = build_terminal_receipt(
                intent,
                status="failed",
                sequence=3,
                result_ref=f"converge-failed-g{next_gen}",
            )
            journal.reconcile(intent, failed_receipt)
            teardown_blocker = self._teardown_failed_candidate(
                service_name=service_name,
                machine=machine,
                resource=resource,
                candidate_workload_id=candidate_workload_id,
                candidate_route_id=candidate_route_id,
                recovered_from_unknown=recovered_any,
            )
            if teardown_blocker is not None:
                return teardown_blocker
            return ServiceReconcileOutcome(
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
            )

        # Persist converged_candidate checkpoint BEFORE settling terminal receipt so a crash
        # between these writes resumes readiness rather than discarding the completed candidate.
        converged_cp = CutoverCheckpoint(
            **{
                **checkpoint.as_dict(),
                "phase": "converged_candidate",
                "candidate_stack_id": converge_res.stack_id,
            }
        )
        self.state.active_cutovers[service_name] = converged_cp
        self._persist_state()

        succeeded_receipt = build_terminal_receipt(
            intent,
            status="succeeded",
            sequence=3,
            result_ref=converge_res.result_ref,
        )
        journal.reconcile(intent, succeeded_receipt)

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
        """Step C readiness/state-schema verification + candidate teardown on failure + Step D."""
        _, komodo, _ = self._require_live_adapters()
        assert cp.candidate_stack_id is not None
        try:
            readiness = komodo.verify_candidate_readiness(
                cp.service_name,
                machine=cp.machine,
                resource=resource,
                stack_id=cp.candidate_stack_id,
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
            teardown_blocker = self._teardown_failed_candidate(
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
                else (
                    "candidate-not-ready"
                    if not readiness.ready
                    else "state-schema-incompatible"
                )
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

        verified_cp = CutoverCheckpoint(**{**cp.as_dict(), "phase": "verified_candidate"})
        self.state.active_cutovers[cp.service_name] = verified_cp
        self._persist_state()
        return self._complete_cutover_from_checkpoint(
            verified_cp,
            host_states=host_states,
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

        lock_path = self._resolve_lifecycle_lock_path(dry_run=dry_run)
        with controller_lifecycle_lease(lock_path, timeout_seconds=self._lock_timeout_seconds):
            if not dry_run and self._owns_state_path and self._state_path is not None:
                self.state = ReconcileState.load(self._state_path)
                self.invalidate_observation_cache()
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

        compiled_candidate: dict[str, Any] = (
            load_or_compile_manifest(candidate_manifest)
            if isinstance(candidate_manifest, (str, bytes))
            else dict(candidate_manifest)
        )
        compiled_previous: dict[str, Any] | None = (
            None
            if previous_manifest is None
            else (
                load_or_compile_manifest(previous_manifest)
                if isinstance(previous_manifest, (str, bytes))
                else dict(previous_manifest)
            )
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

        # 5. Classify host reachability (unreachable -> unknown, never absent).
        all_machines: set[str] = set(compiled_candidate["machines"])
        if compiled_previous is not None:
            all_machines.update(compiled_previous["machines"])
        for lkg in self.state.last_known_good.values():
            all_machines.add(lkg.machine)
        for cp in self.state.active_cutovers.values():
            all_machines.add(cp.machine)
            if cp.predecessor_machine:
                all_machines.add(cp.predecessor_machine)
        for pending in self.state.pending_retirements:
            all_machines.add(pending.machine)
        host_states: dict[str, str] = {
            machine: ("reachable" if self._host_probe.is_reachable(machine) else "unknown")
            for machine in sorted(all_machines)
        }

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
            self.invalidate_observation_cache(svc_name)
            outcomes.append(
                reconcile_deletion(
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
            )

        # 6b. Retry any deferred predecessor retirements whose hosts are now reachable.
        if not dry_run and self.state.pending_retirements:
            _, komodo, _ = self._require_live_adapters()
            process_pending_retirements(
                state=self.state,
                komodo=komodo,
                host_states=host_states,
                persist_state=self._persist_state,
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

        for svc_name in topological_service_order(cand_services):
            outcomes.append(
                self._reconcile_service(
                    preflight_plans[svc_name],
                    verified_release=verified_release,
                    approved_rollback=approved_rollback,
                    host_states=host_states,
                    dry_run=dry_run,
                    recheck_release_floor=_recheck_release_floor,
                )
            )

        bad_statuses = {
            "rolled_back_candidate", "komodo_timeout", "readiness_timeout",
            "gateway_timeout", "recovery_pending", "refused_blind_retry",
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
