"""Recover a retained child's custody without reopening its original claim."""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
import re
import stat
from typing import Any

import yaml

from . import (
    activity, checkout_relocation_state, claim_handoffs,
    claims_selectors, execution_spaces, finalize, git_ops, legacy_wsl_record_locality,
    output, receiving_allocation, record_cache, record_reporting, retained_checkout, sessions,
    tracking, tracking_claims, tracking_lookup, worktree_identity,
)
from . import config as cfg, state_root as state_root_mod
from .tracking_claims import ClaimRef, ResourceClaim, format_claim_ref, parse_claim_ref
from .tracking_controller_relations import end_controller_relation

SCHEMA = "agent-worktrees.retained-custody-recovery"
VERSION = 1
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_CHANGED = "tracking record changed; inspect again before applying custody recovery"


class CustodyRecoveryError(ValueError):
    """The proof or application of custody recovery was refused."""


@dataclass(frozen=True)
class _Subject:
    path: Path
    observed: bytes
    record: tracking.WorktreeRecord
    config: cfg.Config


@dataclass(frozen=True)
class _Proof:
    child: _Subject
    parent: _Subject
    recipient: _Subject
    child_ref: str
    parent_ref: str
    recipient_ref: str
    released_edge: ResourceClaim


def _qualified(ref: str, role: str, *, allow_session: bool = False) -> ClaimRef:
    parsed = parse_claim_ref(ref)
    if (
        parsed is None or not parsed.is_qualified or parsed.is_anchor
        or parsed.project is None or not cfg._PROJECT_NAME_RE.fullmatch(parsed.project)
        or not _safe_component(parsed.worktree_id) or not _safe_component(parsed.project)
        or (not allow_session and ref != parsed.canonical())
        or (parsed.session is not None and not (allow_session and _safe_component(parsed.session)))
    ):
        raise CustodyRecoveryError(f"{role} must be an exact machine/project/worktree_id reference")
    return parsed


def _safe_component(value: str) -> bool:
    return bool(_SAFE_ID.fullmatch(value)) and ".." not in value and not value.endswith(".")


def _record_path(ref: ClaimRef) -> Path:
    return cfg.project_dir(ref.project) / "worktrees" / f"{ref.worktree_id}.yaml"


def _read(path: Path, role: str) -> bytes:
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise CustodyRecoveryError(f"{role} tracking record is missing") from exc
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        or path.resolve().parent != path.parent.resolve()
    ):
        raise CustodyRecoveryError(f"{role} tracking record is not a regular file inside its tracking directory")
    return path.read_bytes()


def _subject(ref: ClaimRef, path: Path, role: str) -> _Subject:
    observed = _read(path, role)
    record = tracking.load_record(path)
    if (record.repo, record.worktree_id) != (ref.project, ref.worktree_id):
        raise CustodyRecoveryError(f"{role} tracking record does not match its reference")
    return _Subject(path, observed, record, execution_spaces.project_record_config(record))


def _actor(ref: ClaimRef) -> tuple[str | None, str | None, str]:
    return ref.machine, ref.project, ref.worktree_id


def _check_original_machine(ref: ClaimRef, subject: _Subject, role: str) -> None:
    if ref.machine == subject.record.execution_machine:
        return
    historical = ClaimRef(machine=ref.machine, project=ref.project, worktree_id=ref.worktree_id)
    if legacy_wsl_record_locality.resolve_legacy_wsl_owner_ref(historical, subject.config) != subject.path:
        raise CustodyRecoveryError(f"{role} machine does not match its tracking record")


def _prove_child(ref: ClaimRef, path: Path) -> tuple[_Subject, ClaimRef]:
    child = _subject(ref, path, "child")
    record = child.record
    if record.status in {"finalized", "finalizing", "archived", "orphaned"}:
        raise CustodyRecoveryError(f"child is {record.status}; it must be unfinalized")
    if record.is_paired or record.pair_ref or record.pair_id or record.pair_role == "knowledge":
        raise CustodyRecoveryError("child belongs to a worktree pair")
    if record.receiving_allocation_present:
        raise CustodyRecoveryError("child has a receiving allocation")
    checkout_relocation_state.require_idle(path)
    record_reporting.require_current_subject(record, child.config)
    _check_original_machine(ref, child, "child")
    if not retained_checkout.is_local(record, child.config):
        raise CustodyRecoveryError("child has no proven local managed Git checkout")
    owner = _qualified(record.owner_ref or "", "original parent", allow_session=True)
    if record.controller_metadata_opaque:
        raise CustodyRecoveryError("child controller metadata is opaque")
    for relation in record.controllers:
        if relation.state != "active":
            continue
        controller = parse_claim_ref(relation.controller_ref or "")
        if controller is None or _actor(controller) != _actor(owner):
            raise CustodyRecoveryError("child has an active controller other than its original parent")
    return child, owner


def _matching_claims(owner: tracking.WorktreeRecord, child: tracking.WorktreeRecord) -> list[ResourceClaim]:
    matches = []
    for claim in owner.resources:
        ref = parse_claim_ref(claim.ref)
        if ref is not None and ref.worktree_id == child.worktree_id and (
            ref.project if ref.is_qualified else owner.repo
        ) == child.repo:
            matches.append(claim)
    return matches


def _prove_parent(owner: ClaimRef, path: Path, child: _Subject, parent_ref: str) -> tuple[_Subject, ResourceClaim]:
    parent = _subject(owner, path, "original parent")
    record = parent.record
    record_reporting.require_current_subject(record, parent.config)
    if not tracking_lookup.local_receiving_subjects(child.record, record):
        raise CustodyRecoveryError("original parent and child do not share a proven local execution space")
    _check_original_machine(owner, parent, "original parent")
    if record.status != "finalized":
        raise CustodyRecoveryError(f"original parent must be finalized, not {record.status}")
    live = sessions.verify_worktree_active(record, strict=True)
    if not live.probes_ok or live.active or live.mux_live or finalize._has_live_session(record):
        raise CustodyRecoveryError("original parent has live sessions or its inactivity could not be verified")
    if any(claim.metadata_opaque for claim in record.resources):
        raise CustodyRecoveryError("original parent has opaque claim metadata")
    matches = _matching_claims(record, child.record)
    if len(matches) != 1:
        raise CustodyRecoveryError("original parent must have exactly one claim targeting the child")
    edge = matches[0]
    ref = parse_claim_ref(edge.ref)
    if (
        edge.kind != "worktree" or edge.state != "released"
        or edge.metadata_opaque or edge.has_producer or edge.handoff_bundle
        or ref is None or not ref.is_qualified or ref.session or ref.machine != owner.machine
    ):
        raise CustodyRecoveryError("original parent's claim is not an unreserved, qualified released worktree claim")
    if claim_handoffs.active_bundle_for_claim(parent_ref, edge.ref, maximum_bytes=1024 * 1024):
        raise CustodyRecoveryError("original parent's released claim is referenced by an active handoff bundle")
    return parent, edge


def _prove_recipient(ref: ClaimRef, path: Path, child: _Subject) -> _Subject:
    recipient = _subject(ref, path, "recipient")
    record = recipient.record
    if ref.machine != record.execution_machine:
        raise CustodyRecoveryError("recipient machine does not match its current execution space")
    if record.status != "active" or record.pair_role == "knowledge":
        raise CustodyRecoveryError("recipient must be an active worktree and not a knowledge sibling")
    checkout_relocation_state.require_idle(path)
    execution_spaces.require_record_mutation(record, recipient.config, recover_receiving=False)
    if not tracking_lookup.local_receiving_subjects(child.record, record):
        raise CustodyRecoveryError("recipient and child do not share a proven local execution space")
    if any(claim.metadata_opaque for claim in record.resources):
        raise CustodyRecoveryError("recipient has opaque claim metadata")
    if _matching_claims(record, child.record):
        raise CustodyRecoveryError("recipient already has a claim targeting the child")
    if not retained_checkout.is_local(record, recipient.config):
        raise CustodyRecoveryError("recipient has no proven local checkout ownership")
    return recipient


def _prove(child_ref: str, recipient_ref: str) -> _Proof:
    child = _qualified(child_ref, "child")
    recipient = _qualified(recipient_ref, "recipient")
    child_path, recipient_path = _record_path(child), _record_path(recipient)
    if _actor(child)[1:] == _actor(recipient)[1:] or child_path.resolve() == recipient_path.resolve():
        raise CustodyRecoveryError("child and recipient must be different worktrees")
    subject, owner = _prove_child(child, child_path)
    parent_path = _record_path(owner)
    if parent_path.resolve() in {child_path.resolve(), recipient_path.resolve()}:
        raise CustodyRecoveryError("original parent must be different from the child and recipient")
    parent_ref = format_claim_ref(owner.machine, owner.project, owner.worktree_id)
    parent, edge = _prove_parent(owner, parent_path, subject, parent_ref)
    # The read-only allocation check can itself require a proven original edge.
    if receiving_allocation.has_retained_receiving_operation(subject.record, child_path.parent):
        raise CustodyRecoveryError("child has a retained receiving allocation")
    receiver = _prove_recipient(recipient, recipient_path, subject)
    canonical_child = format_claim_ref(
        subject.record.execution_machine, subject.record.repo, subject.record.worktree_id,
    )
    return _Proof(subject, parent, receiver, canonical_child, parent_ref, recipient_ref, edge)


def _identity(subject: _Subject, ref: str) -> dict[str, object]:
    record = subject.record
    return {
        "ref": ref, "project": record.repo, "worktree_id": record.worktree_id,
        "status": record.status, "creation_nonce": record.creation_nonce,
    }


def _result(proof: _Proof, claim: ResourceClaim | None = None) -> dict[str, Any]:
    child = proof.child.record
    edge = proof.released_edge
    applied = claim is not None
    result: dict[str, Any] = {
        "schema": SCHEMA, "version": VERSION, "mode": "apply" if applied else "preview",
        "eligible": True, "applied": applied, "cleanup_authorized": False, "error": None,
        "child": {
            **_identity(proof.child, proof.child_ref), "owner_ref": child.owner_ref,
            "checkout_path": child.worktree_path, "branch": child.branch,
        },
        "original_parent": _identity(proof.parent, proof.parent_ref),
        "released_edge": {
            "kind": edge.kind, "ref": edge.ref, "state": edge.state,
            "created_at": edge.created_at, "note": edge.note,
        },
        "recipient": _identity(proof.recipient, proof.recipient_ref),
    }
    if claim is not None:
        result["transfer_claim"] = claim.to_public_dict()
    return result


@contextmanager
def _handle_refusal() -> Iterator[None]:
    try:
        yield
    except CustodyRecoveryError:
        raise
    except (OSError, ValueError, RuntimeError, yaml.YAMLError, git_ops.GitError) as exc:
        raise CustodyRecoveryError(str(exc)) from exc


def preview(child_ref: str, *, recipient_ref: str) -> dict[str, Any]:
    """Prove custody recovery without writing tracking or checkout state."""
    with _handle_refusal():
        return _result(_prove(child_ref, recipient_ref))
    raise AssertionError("custody proof did not return")


def _require_ready(config: cfg.Config) -> None:
    readiness = state_root_mod.coordination_readiness(config)
    if not readiness.ready:
        raise CustodyRecoveryError(readiness.error or readiness.code)


def _transfer(proof: _Proof) -> ResourceClaim:
    child, recipient = proof.child.record, proof.recipient.record
    child.owner_ref = proof.recipient_ref
    for relation in child.controllers:
        # Proof has already ruled out any other active controller.
        if relation.state == "active" and relation.source == "owner-ref":
            end_controller_relation(
                child, controller_ref=relation.controller_ref, save=False,
            )
    claim = tracking_claims.add_resource_claim(recipient, ResourceClaim(
        kind="worktree",
        ref=format_claim_ref(child.execution_machine, child.repo, child.worktree_id),
        state="active",
        created_at=tracking._now_iso(),
        note=f"custody recovered from finalized parent {proof.parent_ref} (released edge)",
    ), save=False)
    # Publish the obligation before redirecting the child; roll back recipient if child save fails.
    tracking.save_record(recipient, proof.recipient.path)
    try:
        tracking.save_record(child, proof.child.path)
    except Exception:
        tracking._atomic_write(proof.recipient.path, proof.recipient.observed.decode("utf-8"))
        record_cache.clear()
        raise
    return claim


def _check_snapshots(proof: _Proof, observed: dict[Path, bytes]) -> None:
    current = {subject.path: subject.observed for subject in (proof.child, proof.parent, proof.recipient)}
    if current != observed:
        raise CustodyRecoveryError(_CHANGED)
    try:
        unchanged = all(_read(path, "selected") == content for path, content in observed.items())
    except (OSError, CustodyRecoveryError) as exc:
        raise CustodyRecoveryError(_CHANGED) from exc
    if not unchanged:
        raise CustodyRecoveryError(_CHANGED)


def _apply(child_ref: str, recipient_ref: str) -> dict[str, Any]:
    initial = _prove(child_ref, recipient_ref)
    _require_ready(initial.recipient.config)
    observed = {subject.path: subject.observed for subject in (initial.child, initial.parent, initial.recipient)}
    with ExitStack() as locks:
        for path in sorted(observed, key=Path.resolve):
            locks.enter_context(tracking._RecordLock(path, require_sidecar=True))
        _check_snapshots(initial, observed)
        proof = _prove(child_ref, recipient_ref)
        _check_snapshots(proof, observed)
        _require_ready(proof.recipient.config)
        claim = _transfer(proof)
    activity.log_event(
        "custody_recovered", worktree_id=proof.recipient.record.worktree_id,
        project=proof.recipient.record.repo, child=proof.child_ref,
        original_parent=proof.parent_ref, recipient=proof.recipient_ref,
    )
    return _result(proof, claim)


def apply(child_ref: str, *, recipient_ref: str) -> dict[str, Any]:
    """Re-prove under all three record locks and establish the new owner."""
    with _handle_refusal():
        return _apply(child_ref, recipient_ref)
    raise AssertionError("custody recovery did not return")


def _recipient_ref(args: argparse.Namespace) -> str:
    explicit = getattr(args, "claim_owner_ref", None)
    if explicit:
        return str(explicit)
    project = cfg.project_name()
    selected = claims_selectors.worktree_id(args, operation="recover-custody")
    worktree_id = selected or worktree_identity._infer_worktree_id(None, cfg.load_config())
    if not worktree_id or not _safe_component(worktree_id):
        raise CustodyRecoveryError("run inside the recipient worktree or pass --worktree-id or --owner-ref")
    path = _record_path(ClaimRef(project=project, worktree_id=worktree_id))
    _read(path, "recipient")
    record = tracking.load_record(path)
    return format_claim_ref(record.execution_machine, project, worktree_id)


def cmd_recover_custody(args: argparse.Namespace, target: list[str]) -> int:
    """Preview or explicitly accept custody for exactly one retained child."""
    if len(target) != 1:
        message = "claims recover-custody: expected exactly one qualified child reference"
        if args.json:
            return output._json_error(message, 2)
        output.err(message)
        return 2
    try:
        with _handle_refusal():
            recipient = _recipient_ref(args)
        operation = apply if args.apply else preview
        result = operation(target[0], recipient_ref=recipient)
    except CustodyRecoveryError as exc:
        if args.json:
            output._json_output({
                "schema": SCHEMA, "version": VERSION, "mode": "apply" if args.apply else "preview",
                "eligible": False, "applied": False, "cleanup_authorized": False, "error": str(exc),
            })
        else:
            output.err(str(exc))
        return 1
    if args.json:
        output._json_output(result)
    else:
        verb = "Recovered custody of" if args.apply else "Would recover custody of"
        print(f"{verb} {target[0]} for {recipient}.")
        print("This does not authorize cleanup." if args.apply else "Pass --apply to accept custody; cleanup is not authorized.")
    return 0
