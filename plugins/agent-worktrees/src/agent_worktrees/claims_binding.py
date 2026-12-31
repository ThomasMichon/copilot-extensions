"""Exact creator-claim selectors; never task-terminal or settlement authority."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Any

from machine_transport import resolve_machine_selection

from . import config as cfg, execution_spaces, legacy_wsl_record_locality, output, tracking
from .tracking_claims import ClaimRef, ResourceClaim

CONTRACT = "context-handoff-creator-claim/v1"
_MACHINE_RE = re.compile(r"^[A-Za-z0-9_.:@-]{1,256}$")


def record_selector(record: tracking.WorktreeRecord) -> str:
    """Select the verified record incarnation without inventing legacy birth data."""
    if record.creation_nonce:
        return record.creation_nonce
    from .checkout_legacy_identity import attribution_identity

    return attribution_identity(record, record.yaml_path) or ""


def for_claim(record: tracking.WorktreeRecord, claim: ResourceClaim) -> dict[str, Any] | None:
    """Project an already-persisted task claim's exact incarnation."""
    if (
        claim.kind != "task" or claim.has_producer or claim.metadata_opaque
        or not claim.claim_nonce
        or not record.execution_machine or not record.repo or not record.worktree_id
    ):
        return None
    selector = record_selector(record)
    if not selector:
        return None
    return {
        "contract": CONTRACT,
        "machine": record.execution_machine,
        "project": record.repo,
        "worktree_id": record.worktree_id,
        "creation_nonce": selector,
        "claim_nonce": claim.claim_nonce,
        "kind": claim.kind,
        "ref": claim.ref,
    }


def _prove_historical_machine(
    record: tracking.WorktreeRecord, path: Path, legacy_machine: str, config: cfg.Config,
) -> str:
    if not isinstance(legacy_machine, str) or not _MACHINE_RE.fullmatch(legacy_machine):
        raise ValueError("invalid legacy machine selector")
    receiving_config = execution_spaces.project_record_config(record)
    execution_spaces.require_record_mutation(record, receiving_config, recover_receiving=False)
    if legacy_machine.casefold() == record.execution_machine.casefold():
        return record.execution_machine
    legacy_ref = ClaimRef(machine=legacy_machine, project=record.repo, worktree_id=record.worktree_id)
    resolved = legacy_wsl_record_locality.resolve_legacy_wsl_owner_ref(legacy_ref, config)
    if resolved is None or resolved.resolve() != path.resolve():
        raise ValueError("historical machine selector does not name the local creator record")
    receiver_entries = execution_spaces.registry_for_config(receiving_config)
    if not receiver_entries:
        raise ValueError("historical machine selector requires a receiving machine registry")
    try:
        requested = resolve_machine_selection(receiver_entries, legacy_machine, record.platform)
        stored = resolve_machine_selection(receiver_entries, record.execution_machine, record.platform)
    except (ValueError, execution_spaces.ExecutionSpaceError) as exc:
        raise ValueError("historical machine selector is not unambiguously registered") from exc
    if (
        requested.entry is None or stored.entry is None
        or requested.entry.key.casefold() != stored.entry.key.casefold()
    ):
        raise ValueError("historical machine selector does not name the creator execution space")
    return legacy_machine


def cmd_binding(args: argparse.Namespace, ref: str) -> int:
    """Inspect, or explicitly qualify, one owner-selected legacy task claim."""
    from . import claims_cli, resident_recovery, tracking_write

    try:
        owner_ref = getattr(args, "claim_owner_ref", None)
        if not owner_ref:
            raise ValueError("claims binding requires a qualified --owner-ref")
        config = cfg.load_config()
        path, worktree_id, error = claims_cli._resolve_owner_ref_record_path(owner_ref, config)
        if error or path is None:
            raise ValueError(error or "creator claim binding requires its local machine owner")
        record = tracking.load_record(path)
        parsed_owner = tracking.parse_claim_ref(owner_ref)
        owner_machine = parsed_owner.machine if parsed_owner is not None else None
        legacy_machine = getattr(args, "claim_legacy_machine", None)
        qualified_legacy: str | None = None
        if legacy_machine is not None:
            if owner_machine is None or owner_machine.casefold() != record.execution_machine.casefold():
                raise ValueError("claims binding --legacy-machine requires --owner-ref to name the current qualified creator")
            proven = _prove_historical_machine(record, path, legacy_machine, config)
            if proven.casefold() != record.execution_machine.casefold():
                qualified_legacy = proven
        elif owner_machine is not None and owner_machine.casefold() != record.execution_machine.casefold():
            qualified_legacy = _prove_historical_machine(record, path, owner_machine, config)
        if args.apply:
            result = resident_recovery.dispatch_claim("claim_bind", {
                "yaml_path": str(path), "worktree_id": worktree_id, "ref": ref,
            })
            if result.get("error"):
                raise ValueError(result.get("message", "creator claim binding is unavailable"))
            binding = result.get("claim_binding")
        else:
            claim = next((claim for claim in record.resources if claim.ref == ref), None)
            binding = for_claim(record, claim) if claim is not None else None
        if binding is None:
            raise ValueError("creator claim has no verified binding; an explicit owner-qualified --apply is required")
        if qualified_legacy is not None:
            if not isinstance(binding, dict) or str(binding.get("machine", "")).casefold() != record.execution_machine.casefold():
                raise ValueError("creator claim binding does not match proven creator machine")
            binding = {**binding, "legacy_machine": qualified_legacy}
    except tracking_write.ResidentRecoveryHeld as exc:
        return tracking_write.refuse_recovery(exc, json_output=args.json)
    except (OSError, ValueError, execution_spaces.ExecutionSpaceError, tracking_write.AmbiguousWriteOutcome) as exc:
        if args.json:
            return output._json_error(str(exc))
        output.err(str(exc))
        return 1
    if args.json:
        output._json_output({"claim_binding": binding})
    else:
        print(f"creator claim {ref}: {binding['machine']}/{binding['project']}/{binding['worktree_id']}")
    return 0
