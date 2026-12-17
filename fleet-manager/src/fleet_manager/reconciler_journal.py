"""NodeJournal fence helpers and strict live-readback timeout recovery custody."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

from .node_journal import NodeJournal
from .operations import OperationIntent, TargetReceipt
from .planning import PlanError, identifier
from .reconciler_models import KomodoConvergenceAdapter, LiveKomodoState


@dataclass(frozen=True)
class RecoveryOutcome:
    """Result of inspecting and (only when definitively proven) settling a prior journal intent."""

    prior_generation: int
    recovered_from_unknown: bool
    blocker: str | None = None
    settled_status: str | None = None
    live_state: LiveKomodoState | None = None
    intended_effect: Mapping[str, Any] | None = None


def physical_resource_id(machine: str, service_name: str) -> str:
    resource = f"{machine}.{service_name}-stack"
    identifier(resource, "physical resource id")
    return resource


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
    """Return True ONLY if live Komodo readback proves ALL intended converge attributes match."""
    if not live.exists or not live.healthy or live.auto_update_enabled:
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


def recover_prior_operation(
    journal: NodeJournal,
    komodo: KomodoConvergenceAdapter,
    *,
    resource: str,
    machine: str,
    service_name: str,
) -> RecoveryOutcome:
    """Inspect NodeJournal for an unsettled prior operation and settle ONLY on definitive proof.

    - Marks ``succeeded`` ONLY when live Komodo readback proves ALL attributes match
      (operation/intent identity, exact image digest, exact deployment digest, workload identity,
      ``auto_update=False``, ``healthy=True``).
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
        return RecoveryOutcome(prior_generation=prior_gen, recovered_from_unknown=False)

    prior_intent = read_external_owner_intent(journal, resource=resource)
    receipt_check_intent(prior_receipt, prior_intent)
    if status == "accepted":
        journal_begin_external(journal, prior_intent)
        refreshed = journal_inspect_named_external(journal, resource=resource)
        assert refreshed is not None
        receipt_dict = receipt_to_dict(refreshed)

    intent_dict = intent_to_dict(prior_intent)
    expected_op_id = str(intent_dict["operation"])
    expected_dep_digest = str(intent_dict["parameters"]["deployment"])
    evidence_map = journal_read_evidence(journal, prior_intent)
    raw_effect = evidence_map.get("intended-effect")
    intended_effect: Mapping[str, Any] | None = raw_effect if isinstance(raw_effect, Mapping) else None
    expected_action = str(intended_effect.get("action", "converge")) if intended_effect else "converge"
    expected_workload_id = (
        str(intended_effect["workload_id"])
        if intended_effect and isinstance(intended_effect.get("workload_id"), str)
        else None
    )

    live = komodo.inspect_resource(
        resource,
        machine=machine,
        service_name=service_name,
        workload_id=expected_workload_id,
    )
    if live.in_progress:
        return RecoveryOutcome(
            prior_generation=prior_gen,
            recovered_from_unknown=True,
            blocker="prior-operation-in-progress",
            live_state=live,
            intended_effect=intended_effect,
        )

    next_seq = int(receipt_dict["sequence"]) + 1
    if expected_action == "delete":
        if live.readback_authoritative and not live.exists:
            terminal = build_terminal_receipt(
                prior_intent,
                status="succeeded",
                sequence=next_seq,
                result_ref=live.result_ref or f"recovered-delete-g{prior_gen}",
            )
            journal.reconcile(prior_intent, terminal)
            return RecoveryOutcome(
                prior_generation=prior_gen,
                recovered_from_unknown=True,
                settled_status="succeeded",
                live_state=live,
                intended_effect=intended_effect,
            )
        return RecoveryOutcome(
            prior_generation=prior_gen,
            recovered_from_unknown=True,
            blocker="inconclusive-delete-readback-fence-kept-unknown",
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
