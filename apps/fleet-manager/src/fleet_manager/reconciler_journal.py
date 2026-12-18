"""NodeJournal fence helpers and strict live-readback timeout recovery custody."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from .node_journal import NodeJournal
from .operations import OperationIntent, TargetReceipt
from .planning import PlanError
from .reconciler_approvals import physical_resource_id as physical_resource_id
from .reconciler_models import (
    CutoverCheckpoint,
    GatewayRouteAdapter,
    KomodoConvergeError,
    KomodoConvergenceAdapter,
    KomodoTimeoutError,
    LastKnownGood,
    LiveKomodoState,
    ReconcileState,
    ServiceReconcileOutcome,
)


@dataclass(frozen=True)
class RecoveryOutcome:
    """Result of inspecting and (only when definitively proven) settling a prior journal intent."""

    prior_generation: int
    recovered_from_unknown: bool
    blocker: str | None = None
    settled_status: str | None = None
    live_state: LiveKomodoState | None = None
    intended_effect: Mapping[str, Any] | None = None
    unsent_canceled: bool = False
    settled_delete_targets: tuple[tuple[str | None, str | None], ...] = ()
    prior_status: str | None = None
    prior_operation_id: str | None = None
    timed_out: bool = False


def read_external_owner_intent(journal: NodeJournal, *, resource: str) -> OperationIntent:
    """Read the exact stored OperationIntent for a named external resource from NodeJournal."""
    connection = sqlite3.connect(
        journal.path.as_uri() + "?mode=ro",
        uri=True,
        timeout=5,
    )
    try:
        row = connection.execute(
            "SELECT o.intent FROM external_owners e "
            "JOIN operations o ON o.id = e.operation_id "
            "WHERE e.resource = ?",
            (resource,),
        ).fetchone()
    finally:
        connection.close()
    if row is None:
        raise PlanError("external resource owner intent is missing from node journal")
    return OperationIntent(bytes(row[0]))


def intent_to_dict(intent: OperationIntent) -> dict[str, Any]:
    return cast(dict[str, Any], cast(Any, intent).to_dict())


def intent_from_dict(value: dict[str, Any]) -> OperationIntent:
    return cast(OperationIntent, cast(Any, OperationIntent).from_dict(value))


def receipt_to_dict(receipt: TargetReceipt) -> dict[str, Any]:
    return cast(dict[str, Any], cast(Any, receipt).to_dict())


def receipt_from_dict(value: dict[str, Any]) -> TargetReceipt:
    return cast(TargetReceipt, cast(Any, TargetReceipt).from_dict(value))


def receipt_check_intent(receipt: TargetReceipt, intent: OperationIntent) -> None:
    cast(Any, receipt).check_intent(intent)


def journal_inspect_named_external(journal: NodeJournal, *, resource: str) -> TargetReceipt | None:
    return cast(TargetReceipt | None, cast(Any, journal).inspect_named_external(resource=resource))


def journal_accept_named_external(
    journal: NodeJournal, intent: OperationIntent, *, resource: str
) -> TargetReceipt:
    return cast(TargetReceipt, cast(Any, journal).accept_named_external(intent, resource=resource))


def journal_begin_external(journal: NodeJournal, intent: OperationIntent) -> bool:
    return bool(cast(Any, journal).begin_external(intent))


def journal_retain_evidence(
    journal: NodeJournal, intent: OperationIntent, *, name: str, evidence: Mapping[str, Any]
) -> None:
    cast(Any, journal).retain_external_evidence(intent, name=name, evidence=dict(evidence))


def journal_read_evidence(journal: NodeJournal, intent: OperationIntent) -> dict[str, Any]:
    return cast(dict[str, Any], cast(Any, journal).external_evidence(intent))


def build_terminal_receipt(
    intent: OperationIntent,
    *,
    status: str,
    sequence: int,
    result_ref: str,
) -> TargetReceipt:
    body = intent_to_dict(intent)
    del body["parameters"]
    body.update(
        schema="fleet-manager.target-receipt",
        request_digest=intent.request_digest,
        status=status,
        sequence=sequence,
        result_ref=result_ref,
    )
    return receipt_from_dict(body)


def _live_matches_converge_intent(
    live: LiveKomodoState,
    *,
    prior_gen: int,
    expected_op_id: str,
    expected_dep_digest: str,
    intended_effect: Mapping[str, Any] | None,
) -> bool:
    """Return True ONLY if authoritative live Komodo readback proves convergence completed.

    Health is intentionally checked separately in Step C readiness verification so an
    unhealthy recovered candidate settles convergence and proceeds to teardown/cleanup
    instead of deadlocking recovery and deletion.
    """
    if not live.readback_authoritative or not live.exists or live.auto_update_enabled:
        return False
    if not live.stack_id:
        return False
    if live.generation != prior_gen:
        return False
    if live.operation_id != expected_op_id:
        return False
    if live.deployment_digest != expected_dep_digest:
        return False
    if intended_effect is None:
        return False
    expected_image = intended_effect.get("image")
    if not isinstance(expected_image, str) or live.running_image != expected_image:
        return False
    expected_img_digest = intended_effect.get("image_digest")
    if (
        live.running_image_digest is not None
        and isinstance(expected_img_digest, str)
        and live.running_image_digest != expected_img_digest
    ):
        return False
    expected_workload_id = intended_effect.get("workload_id")
    if isinstance(expected_workload_id, str) and expected_workload_id:
        if live.workload_id != expected_workload_id:
            return False
    return True


def _extract_delete_targets(
    intended_effect: Mapping[str, Any] | None,
    *,
    fallback_workload_id: str | None,
) -> list[tuple[str | None, str | None]]:
    """Extract deduplicated (workload_id, stack_id) targets from recorded delete evidence."""
    targets: list[tuple[str | None, str | None]] = []
    seen: set[tuple[str | None, str | None]] = set()
    raw_workloads = intended_effect.get("workloads") if intended_effect is not None else None
    if isinstance(raw_workloads, list) and raw_workloads:
        for entry in raw_workloads:
            if not isinstance(entry, Mapping):
                continue
            raw_wid = entry.get("workload_id")
            raw_sid = entry.get("stack_id")
            wid = str(raw_wid) if isinstance(raw_wid, str) and raw_wid else None
            sid = str(raw_sid) if isinstance(raw_sid, str) and raw_sid else None
            key = (wid, sid)
            if key not in seen:
                seen.add(key)
                targets.append(key)
    if not targets:
        targets.append((fallback_workload_id, None))
    return targets


def _settle_unsent_accepted(
    journal: NodeJournal,
    prior_intent: OperationIntent,
    *,
    resource: str,
    prior_gen: int,
    was_unknown: bool,
    intended_effect: Mapping[str, Any] | None,
) -> RecoveryOutcome:
    """Atomically cancel a known-unsent accepted intent without converting it to ambiguous UNKNOWN.

    Retains durable ``unsent-cancellation`` evidence BEFORE ``begin_external`` so even a crash
    between ``begin_external`` and ``reconcile`` proves on restart that no remote call was sent.
    """
    if not was_unknown:
        journal_retain_evidence(
            journal,
            prior_intent,
            name="unsent-cancellation",
            evidence={"canceled_before_send": True, "generation": prior_gen},
        )
        journal_begin_external(journal, prior_intent)
    refreshed = journal_inspect_named_external(journal, resource=resource)
    assert refreshed is not None
    refreshed_dict = receipt_to_dict(refreshed)
    next_seq = int(refreshed_dict["sequence"]) + 1
    canceled = build_terminal_receipt(
        prior_intent,
        status="failed",
        sequence=next_seq,
        result_ref=f"canceled-unsent-g{prior_gen}",
    )
    journal.reconcile(prior_intent, canceled)
    return RecoveryOutcome(
        prior_generation=prior_gen,
        recovered_from_unknown=was_unknown,
        settled_status="failed",
        live_state=None,
        intended_effect=intended_effect,
        unsent_canceled=True,
    )


def _recover_delete_operation(
    journal: NodeJournal,
    komodo: KomodoConvergenceAdapter,
    *,
    prior_intent: OperationIntent,
    resource: str,
    machine: str,
    service_name: str,
    prior_gen: int,
    next_seq: int,
    intended_effect: Mapping[str, Any] | None,
    fallback_workload_id: str | None,
) -> RecoveryOutcome:
    """Inspect every recorded delete target and resume idempotent stops for still-running ones."""
    targets = _extract_delete_targets(intended_effect, fallback_workload_id=fallback_workload_id)
    remaining_running: list[tuple[str | None, str | None]] = []
    last_live: LiveKomodoState | None = None
    result_ref: str | None = None

    for wid, sid in targets:
        try:
            live = komodo.inspect_resource(
                resource,
                machine=machine,
                service_name=service_name,
                workload_id=wid,
            )
        except (KomodoTimeoutError, TimeoutError):
            return RecoveryOutcome(
                prior_generation=prior_gen,
                recovered_from_unknown=True,
                blocker="komodo-delete-readback-timeout-fence-kept-unknown",
                live_state=last_live,
                intended_effect=intended_effect,
                timed_out=True,
            )
        last_live = live
        if live.in_progress:
            return RecoveryOutcome(
                prior_generation=prior_gen,
                recovered_from_unknown=True,
                blocker="prior-operation-in-progress",
                live_state=live,
                intended_effect=intended_effect,
            )
        if not live.readback_authoritative:
            return RecoveryOutcome(
                prior_generation=prior_gen,
                recovered_from_unknown=True,
                blocker="inconclusive-delete-readback-fence-kept-unknown",
                live_state=live,
                intended_effect=intended_effect,
            )
        if live.exists:
            workload_mismatch = (
                wid is not None
                and live.workload_id is not None
                and live.workload_id != wid
            )
            stack_mismatch = (
                sid is not None
                and live.stack_id is not None
                and live.stack_id != sid
            )
            unverified_stack_override = (
                wid is not None
                and sid is None
                and live.stack_id is not None
                and live.workload_id != wid
            )
            if workload_mismatch or stack_mismatch or unverified_stack_override:
                return RecoveryOutcome(
                    prior_generation=prior_gen,
                    recovered_from_unknown=True,
                    blocker="delete-recovery-identity-mismatch-fence-kept-unknown",
                    live_state=live,
                    intended_effect=intended_effect,
                )
            remaining_running.append((wid, sid if sid is not None else live.stack_id))
        elif live.result_ref and result_ref is None:
            result_ref = live.result_ref

    for wid, sid in remaining_running:
        try:
            komodo.stop_service(
                service_name,
                machine=machine,
                resource=resource,
                preserve_volumes=True,
                workload_id=wid,
                stack_id=sid,
            )
        except (KomodoTimeoutError, TimeoutError):
            return RecoveryOutcome(
                prior_generation=prior_gen,
                recovered_from_unknown=True,
                blocker="delete-recovery-stop-timeout-fence-kept-unknown",
                live_state=last_live,
                intended_effect=intended_effect,
            )
        except KomodoConvergeError:
            return RecoveryOutcome(
                prior_generation=prior_gen,
                recovered_from_unknown=True,
                blocker="delete-recovery-stop-failed-fence-kept-unknown",
                live_state=last_live,
                intended_effect=intended_effect,
            )

    terminal = build_terminal_receipt(
        prior_intent,
        status="succeeded",
        sequence=next_seq,
        result_ref=result_ref or f"recovered-delete-g{prior_gen}",
    )
    journal.reconcile(prior_intent, terminal)
    return RecoveryOutcome(
        prior_generation=prior_gen,
        recovered_from_unknown=True,
        settled_status="succeeded",
        live_state=last_live,
        intended_effect=intended_effect,
        settled_delete_targets=tuple(targets),
    )


def recover_prior_operation(
    journal: NodeJournal,
    komodo: KomodoConvergenceAdapter,
    *,
    resource: str,
    machine: str,
    service_name: str,
) -> RecoveryOutcome:
    """Inspect NodeJournal for an unsettled prior operation and settle ONLY on authoritative proof.

    - Known-unsent ``accepted`` intents (crashed before ``begin_external``) are cleanly canceled
      with durable ``unsent-cancellation`` evidence rather than becoming ambiguous ``UNKNOWN``.
    - Marks ``succeeded`` ONLY when authoritative live Komodo readback proves convergence
      completed with matching operation/intent identity, stack identity, exact image digest,
      exact deployment digest, workload identity, and ``auto_update=False`` (independent of
      candidate health so Step C readiness verification or deletion can clean up unhealthy
      recovered candidates).
    - For ``delete`` intents, inspects every recorded target in ``workloads`` and resumes
      idempotent stops for targets proven still running with no delete in flight, retaining
      ``UNKNOWN`` only for unresolved/in-progress/non-authoritative effects.
    - Marks ``failed`` ONLY when live readback is authoritative, no operation is in flight, AND
      proves the target workload was definitively not mutated / absent.
    - Otherwise keeps the fence ``UNKNOWN`` and refuses retry until live proof resolves it.
    """
    prior_receipt = journal_inspect_named_external(journal, resource=resource)
    if prior_receipt is None:
        return RecoveryOutcome(prior_generation=0, recovered_from_unknown=False)
    receipt_dict = receipt_to_dict(prior_receipt)
    prior_gen = int(receipt_dict["generation"])
    status = str(receipt_dict["status"])
    if status in ("succeeded", "failed"):
        op_id = receipt_dict.get("operation")
        return RecoveryOutcome(
            prior_generation=prior_gen,
            recovered_from_unknown=False,
            prior_status=status,
            prior_operation_id=str(op_id) if isinstance(op_id, str) and op_id else None,
        )

    prior_intent = read_external_owner_intent(journal, resource=resource)
    receipt_check_intent(prior_receipt, prior_intent)
    evidence_map = journal_read_evidence(journal, prior_intent)
    raw_effect = evidence_map.get("intended-effect")
    intended_effect: Mapping[str, Any] | None = raw_effect if isinstance(raw_effect, Mapping) else None

    if status == "accepted":
        return _settle_unsent_accepted(
            journal,
            prior_intent,
            resource=resource,
            prior_gen=prior_gen,
            was_unknown=False,
            intended_effect=intended_effect,
        )

    raw_cancel = evidence_map.get("unsent-cancellation")
    if isinstance(raw_cancel, Mapping) and raw_cancel.get("canceled_before_send") is True:
        return _settle_unsent_accepted(
            journal,
            prior_intent,
            resource=resource,
            prior_gen=prior_gen,
            was_unknown=True,
            intended_effect=intended_effect,
        )

    intent_dict = intent_to_dict(prior_intent)
    expected_op_id = str(intent_dict["operation"])
    expected_dep_digest = str(intent_dict["parameters"]["deployment"])
    expected_action = str(intended_effect.get("action", "converge")) if intended_effect else "converge"
    expected_workload_id = (
        str(intended_effect["workload_id"])
        if intended_effect and isinstance(intended_effect.get("workload_id"), str)
        else None
    )

    next_seq = int(receipt_dict["sequence"]) + 1
    if expected_action == "delete":
        return _recover_delete_operation(
            journal,
            komodo,
            prior_intent=prior_intent,
            resource=resource,
            machine=machine,
            service_name=service_name,
            prior_gen=prior_gen,
            next_seq=next_seq,
            intended_effect=intended_effect,
            fallback_workload_id=expected_workload_id,
        )

    try:
        live = komodo.inspect_resource(
            resource,
            machine=machine,
            service_name=service_name,
            workload_id=expected_workload_id,
        )
    except (KomodoTimeoutError, TimeoutError):
        return RecoveryOutcome(
            prior_generation=prior_gen,
            recovered_from_unknown=True,
            blocker="komodo-readback-timeout-fence-kept-unknown",
            intended_effect=intended_effect,
            timed_out=True,
        )
    if live.in_progress:
        return RecoveryOutcome(
            prior_generation=prior_gen,
            recovered_from_unknown=True,
            blocker="prior-operation-in-progress",
            live_state=live,
            intended_effect=intended_effect,
        )

    if _live_matches_converge_intent(
        live,
        prior_gen=prior_gen,
        expected_op_id=expected_op_id,
        expected_dep_digest=expected_dep_digest,
        intended_effect=intended_effect,
    ):
        result_ref = live.result_ref if live.result_ref else f"recovered-gen-{prior_gen}"
        terminal = build_terminal_receipt(
            prior_intent,
            status="succeeded",
            sequence=next_seq,
            result_ref=result_ref,
        )
        journal.reconcile(prior_intent, terminal)
        return RecoveryOutcome(
            prior_generation=prior_gen,
            recovered_from_unknown=True,
            settled_status="succeeded",
            live_state=live,
            intended_effect=intended_effect,
        )

    if live.readback_authoritative and (not live.exists or live.definitively_not_mutated):
        terminal = build_terminal_receipt(
            prior_intent,
            status="failed",
            sequence=next_seq,
            result_ref=f"recovered-absent-gen-{prior_gen}",
        )
        journal.reconcile(prior_intent, terminal)
        return RecoveryOutcome(
            prior_generation=prior_gen,
            recovered_from_unknown=True,
            settled_status="failed",
            live_state=live,
            intended_effect=intended_effect,
        )

    # Inconclusive live readback: keep fence UNKNOWN and refuse retry until resolved!
    return RecoveryOutcome(
        prior_generation=prior_gen,
        recovered_from_unknown=True,
        blocker="inconclusive-live-readback-fence-kept-unknown",
        live_state=live,
        intended_effect=intended_effect,
    )


def recover_staged_candidate_checkpoint(
    active_cp: CutoverCheckpoint,
    *,
    rec: RecoveryOutcome,
    resource: str,
    komodo: KomodoConvergenceAdapter,
    state: ReconcileState,
    persist_state: Callable[[], None],
) -> tuple[CutoverCheckpoint | None, ServiceReconcileOutcome | None]:
    """Promote a staged checkpoint to converged_candidate when journal/Komodo proves completion."""
    if (
        rec.settled_status == "succeeded"
        and rec.live_state is not None
        and rec.live_state.stack_id is not None
    ):
        converged_cp = CutoverCheckpoint(
            **{
                **active_cp.as_dict(),
                "phase": "converged_candidate",
                "candidate_stack_id": rec.live_state.stack_id,
            }
        )
        state.active_cutovers[active_cp.service_name] = converged_cp
        persist_state()
        return converged_cp, None
    if (
        rec.prior_status == "succeeded"
        and active_cp.operation_id is not None
        and rec.prior_operation_id == active_cp.operation_id
    ):
        try:
            live = komodo.inspect_resource(
                resource,
                machine=active_cp.machine,
                service_name=active_cp.service_name,
                workload_id=active_cp.candidate_workload_id,
            )
        except (KomodoTimeoutError, TimeoutError):
            return (
                None,
                ServiceReconcileOutcome(
                    service_name=active_cp.service_name,
                    machine=active_cp.machine,
                    action="converge",
                    status="recovery_pending",
                    generation=active_cp.generation,
                    image=active_cp.image,
                    workload_id=active_cp.candidate_workload_id,
                    candidate_route_id=active_cp.candidate_route_id,
                    resumed_from_phase="staged_candidate",
                    reason="komodo-staged-candidate-readback-timeout",
                ),
            )
        if live.in_progress or not live.readback_authoritative:
            return (
                None,
                ServiceReconcileOutcome(
                    service_name=active_cp.service_name,
                    machine=active_cp.machine,
                    action="converge",
                    status="recovery_pending",
                    generation=active_cp.generation,
                    image=active_cp.image,
                    workload_id=active_cp.candidate_workload_id,
                    candidate_route_id=active_cp.candidate_route_id,
                    resumed_from_phase="staged_candidate",
                    reason="inconclusive-staged-candidate-readback",
                ),
            )
        if (
            live.exists
            and live.stack_id
            and not live.auto_update_enabled
            and live.generation == active_cp.generation
            and live.workload_id == active_cp.candidate_workload_id
            and (live.operation_id is None or live.operation_id == active_cp.operation_id)
            and (
                not active_cp.converge_digest
                or live.deployment_digest is None
                or live.deployment_digest == active_cp.converge_digest
            )
            and (live.running_image is None or live.running_image == active_cp.image)
        ):
            converged_cp = CutoverCheckpoint(
                **{
                    **active_cp.as_dict(),
                    "phase": "converged_candidate",
                    "candidate_stack_id": live.stack_id,
                }
            )
            state.active_cutovers[active_cp.service_name] = converged_cp
            persist_state()
            return converged_cp, None
    return None, None


@dataclass(frozen=True)
class LiveObservationVerdict:
    """Result of verifying current live serving workload + Gateway serving route health."""

    matches: bool
    authoritative: bool = True
    reason: str | None = None
    timed_out: bool = False


def observe_live_serving_state(
    *,
    lkg: LastKnownGood,
    expected_image_digest: str,
    resource: str,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
) -> LiveObservationVerdict:
    """Verify current Komodo workload and Gateway serving route match LKG and remain healthy."""
    try:
        live = komodo.inspect_resource(
            resource,
            machine=lkg.machine,
            service_name=lkg.service_name,
            workload_id=lkg.workload_id or None,
        )
    except (KomodoTimeoutError, TimeoutError):
        return LiveObservationVerdict(
            matches=False,
            authoritative=False,
            reason="komodo-observation-readback-timeout",
            timed_out=True,
        )
    if not live.readback_authoritative:
        return LiveObservationVerdict(
            matches=False, authoritative=False, reason="non-authoritative-komodo-observation"
        )
    workload_ok = (
        live.exists
        and live.healthy
        and not live.in_progress
        and not live.auto_update_enabled
        and live.running_image == lkg.image
        and (
            live.running_image_digest is None
            or live.running_image_digest == expected_image_digest
        )
        and (not lkg.workload_id or live.workload_id == lkg.workload_id)
        and (not lkg.stack_id or live.stack_id == lkg.stack_id)
        and (live.generation is None or live.generation == lkg.generation)
        and (
            not lkg.converge_digest
            or live.deployment_digest is None
            or live.deployment_digest == lkg.converge_digest
        )
    )
    if not workload_ok:
        return LiveObservationVerdict(
            matches=False, authoritative=True, reason="live-workload-drifted-or-unhealthy"
        )

    try:
        route = gateway.inspect_serving_route(
            lkg.service_name,
            slot=lkg.slot,
            path_prefix=lkg.path_prefix,
        )
    except (KomodoTimeoutError, TimeoutError):
        return LiveObservationVerdict(
            matches=False,
            authoritative=False,
            reason="gateway-observation-readback-timeout",
            timed_out=True,
        )
    if not route.readback_authoritative:
        return LiveObservationVerdict(
            matches=False, authoritative=False, reason="non-authoritative-gateway-observation"
        )
    route_ok = (
        route.exists
        and route.healthy
        and (
            lkg.serving_route_id is None
            or route.serving_route_id == lkg.serving_route_id
        )
        and (route.generation is None or route.generation == lkg.generation)
        and (
            not lkg.workload_id
            or route.workload_id is None
            or route.workload_id == lkg.workload_id
        )
        and (lkg.slot is None or route.slot is None or route.slot == lkg.slot)
        and (
            lkg.path_prefix is None
            or route.path_prefix is None
            or route.path_prefix == lkg.path_prefix
        )
        and (
            lkg.external_exposure is None
            or route.external_exposure is None
            or dict(route.external_exposure) == dict(lkg.external_exposure)
        )
    )
    if not route_ok:
        return LiveObservationVerdict(
            matches=False, authoritative=True, reason="live-serving-route-drifted-or-missing"
        )
    return LiveObservationVerdict(matches=True, authoritative=True)


class LiveObservationCache:
    """Bounded TTL cache gating live no-op observations with explicit mutation invalidation."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 0.0,
        max_entries: int = 256,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._ttl = max(0.0, float(ttl_seconds))
        self._max = max(1, int(max_entries))
        self._clock: Callable[[], float] = clock if clock is not None else time.monotonic
        self._entries: dict[str, tuple[float, str]] = {}

    def invalidate(self, service_name: str | None = None) -> None:
        if service_name is None:
            self._entries.clear()
        else:
            self._entries.pop(service_name, None)

    def check_noop(
        self,
        *,
        lkg: LastKnownGood,
        expected_image_digest: str,
        resource: str,
        gateway: GatewayRouteAdapter,
        komodo: KomodoConvergenceAdapter,
    ) -> ServiceReconcileOutcome | None:
        cache_key = (
            f"{lkg.machine}|{lkg.deployment_digest}|{lkg.workload_id}|"
            f"{lkg.serving_route_id}|{lkg.converge_digest}"
        )
        now = self._clock()
        if self._ttl > 0.0:
            cached = self._entries.get(lkg.service_name)
            if cached is not None and cached[1] == cache_key and now < cached[0]:
                return ServiceReconcileOutcome(
                    service_name=lkg.service_name,
                    machine=lkg.machine,
                    action="noop",
                    status="up_to_date",
                    generation=lkg.generation,
                    image=lkg.image,
                    workload_id=lkg.workload_id,
                    serving_route_id=lkg.serving_route_id,
                    volumes_preserved=True,
                    volumes_deleted=False,
                )
        verdict = observe_live_serving_state(
            lkg=lkg,
            expected_image_digest=expected_image_digest,
            resource=resource,
            gateway=gateway,
            komodo=komodo,
        )
        if not verdict.authoritative:
            self.invalidate(lkg.service_name)
            return ServiceReconcileOutcome(
                service_name=lkg.service_name,
                machine=lkg.machine,
                action="noop",
                status="recovery_pending" if verdict.timed_out else "unknown",
                generation=lkg.generation,
                image=lkg.image,
                workload_id=lkg.workload_id,
                serving_route_id=lkg.serving_route_id,
                volumes_preserved=True,
                volumes_deleted=False,
                reason=verdict.reason,
            )
        if verdict.matches:
            if self._ttl > 0.0:
                if len(self._entries) >= self._max and lkg.service_name not in self._entries:
                    self._entries.pop(next(iter(self._entries)))
                self._entries[lkg.service_name] = (now + self._ttl, cache_key)
            return ServiceReconcileOutcome(
                service_name=lkg.service_name,
                machine=lkg.machine,
                action="noop",
                status="up_to_date",
                generation=lkg.generation,
                image=lkg.image,
                workload_id=lkg.workload_id,
                serving_route_id=lkg.serving_route_id,
                volumes_preserved=True,
                volumes_deleted=False,
            )
        self.invalidate(lkg.service_name)
        return None


@contextmanager
def controller_lifecycle_lease(
    lock_path: Path | None,
    *,
    timeout_seconds: float = 0.0,
) -> Iterator[None]:
    """Acquire an OS + process-local controller lifecycle lease around a live reconcile pass."""
    if lock_path is None:
        yield
        return
    from single_instance_lease import (
        OperationLock,
        OperationLockedError,
        OperationOwnershipError,
    )

    parent = Path(lock_path).parent
    parent.mkdir(parents=True, exist_ok=True)
    resolved = parent.resolve(strict=True) / Path(lock_path).name
    lock = OperationLock(resolved)
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while True:
        try:
            lock.acquire()
            break
        except OperationLockedError as exc:
            if timeout_seconds > 0.0 and time.monotonic() < deadline:
                time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
                continue
            raise PlanError(
                "controller lifecycle lease is already held by another reconcile engine"
            ) from exc
        except OperationOwnershipError as exc:
            raise PlanError(f"controller lifecycle lease ownership error: {exc}") from exc
    try:
        yield
    finally:
        lock.release()


_STATE_BINDING_SCHEMA = "fleet-manager.controller-state-binding"


def enforce_journal_state_binding(binding_path: Path, state_path: Path | None) -> None:
    """Bind one shared journal/lease scope to a single canonical controller-state file."""
    target = Path(binding_path).resolve()
    canonical_state = str(Path(state_path).resolve()) if state_path is not None else None
    if target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PlanError("controller state binding file could not be parsed") from exc
        if (
            not isinstance(raw, Mapping)
            or raw.get("schema") != _STATE_BINDING_SCHEMA
            or raw.get("version") != 1
            or not isinstance(raw.get("state_path"), str)
            or not raw["state_path"]
        ):
            raise PlanError("invalid controller state binding record")
        bound = raw["state_path"]
        if canonical_state is None or canonical_state != bound:
            raise PlanError(
                "conflicting state_path bound to shared journal scope; "
                "all engines sharing a journal must use the same controller-state file"
            )
        return
    if canonical_state is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"schema": _STATE_BINDING_SCHEMA, "version": 1, "state_path": canonical_state},
            sort_keys=True,
        ).encode("utf-8") + b"\n"
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_bytes(payload)
        os.replace(tmp, target)
