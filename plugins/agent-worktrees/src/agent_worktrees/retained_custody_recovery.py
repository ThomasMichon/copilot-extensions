"""Recover a retained child's custody without reopening its original claim."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import re
import stat
from typing import Any

import yaml

from . import (
    activity, checkout_relocation_state, claim_handoffs,
    claims_selectors, execution_spaces, finalize, git_ops, legacy_wsl_record_locality,
    output, receiving_allocation, record_cache, record_reporting, retained_checkout,
    session_liveness, sessions,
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
    owner: ClaimRef
    child_ref: str
    parent_ref: str
    recipient_ref: str
    released_edge: ResourceClaim
    resumed_claim: ResourceClaim | None = None


def _recovery_claim_note(parent_ref: str) -> str:
    return f"custody recovered from finalized parent {parent_ref} (released edge)"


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


def _intent_path(child_path: Path, worktree_id: str) -> Path:
    return child_path.with_name(f"{worktree_id}.custody-recovery.json")


_FileStamp = tuple[bool, int, int, int, int]
_JournalStamp = tuple[_FileStamp, ...]


def _file_stamp(path: Path) -> _FileStamp:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return (False, 0, 0, 0, 0)
    return (True, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _journal_stamp(records_dir: Path) -> _JournalStamp:
    """Nonblocking freshness fingerprint for one project's creation journal and sidecars."""
    journal = records_dir.parent / "workspace-creation.sqlite3"
    return tuple(
        _file_stamp(journal.parent / f"{journal.name}{suffix}")
        for suffix in ("", "-journal", "-wal", "-shm")
    )


def _check_journal(
    records_dir: Path,
    journal_stamps: dict[Path, _JournalStamp] | None,
    check: Callable[[], None],
) -> None:
    """Bracket an outside-lock journal read with its nonblocking freshness stamp."""
    before = _journal_stamp(records_dir)
    if journal_stamps is not None and records_dir in journal_stamps and journal_stamps[records_dir] != before:
        raise CustodyRecoveryError(_CHANGED)
    check()
    after = _journal_stamp(records_dir)
    if after != before:
        raise CustodyRecoveryError(_CHANGED)
    if journal_stamps is not None:
        journal_stamps[records_dir] = before


def _check_pending_intent(
    child_path: Path, child: tracking.WorktreeRecord, *,
    canonical_child: str, parent_ref: str, recipient_ref: str,
) -> Path:
    path = _intent_path(child_path, child.worktree_id)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return path
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        or path.resolve().parent != path.parent.resolve()
    ):
        raise CustodyRecoveryError("pending custody recovery intent is invalid or redirected")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise CustodyRecoveryError("pending custody recovery intent cannot be read") from exc
    if (
        not isinstance(data, dict) or data.get("version") != 1
        or data.get("child_ref") != canonical_child
        or data.get("child_creation_nonce") != child.creation_nonce
        or not isinstance(data.get("original_parent_ref"), str) or not data["original_parent_ref"]
        or not isinstance(data.get("recipient_ref"), str) or not data["recipient_ref"]
    ):
        raise CustodyRecoveryError("pending custody recovery intent conflicts with current records")
    if data["original_parent_ref"] == parent_ref:
        if data["recipient_ref"] != recipient_ref:
            raise CustodyRecoveryError(
                f"an interrupted custody recovery for this child is pending for {data['recipient_ref']}; "
                "resume that recipient instead of selecting another"
            )
        return path
    # A prior transfer that crashed after saving the child (before unlinking the
    # intent) is proven complete once its recipient became the child's current
    # finalized parent holding the released edge.
    if data["recipient_ref"] == parent_ref:
        return path
    raise CustodyRecoveryError("pending custody recovery intent conflicts with current records")


def _reject_ownership_cycle(
    recipient_record: tracking.WorktreeRecord, recipient_config: cfg.Config, child_path: Path,
    *, check_journals: bool = True, journal_dirs: set[Path] | None = None,
    journal_stamps: dict[Path, _JournalStamp] | None = None,
) -> None:
    """Reject recipients whose ancestor ownership chain leads back to the retained child."""
    target = child_path.resolve()
    visited: set[Path] = {recipient_record.yaml_path.resolve()}
    current, current_config = recipient_record, recipient_config
    for _ in range(32):
        if not current.owner_ref:
            return
        owner = parse_claim_ref(current.owner_ref)
        if owner is None or not owner.is_qualified:
            raise CustodyRecoveryError("recipient owner cannot be proven locally")
        owner_path = retained_checkout.resolve_owner(owner, current_config, child=current)
        if owner_path is None:
            if current.receiving_allocation_present:
                if journal_dirs is not None:
                    journal_dirs.add(current.yaml_path.parent)
                if check_journals:
                    cur, cur_cfg = current, current_config

                    def _check_ancestor_receipt() -> None:
                        receiving_allocation.require_record(cur, cur_cfg, local_record=True)

                    _check_journal(cur.yaml_path.parent, journal_stamps, _check_ancestor_receipt)
                if owner.machine != current.execution_machine:
                    return
            raise CustodyRecoveryError("recipient owner cannot be proven locally")
        resolved = owner_path.resolve()
        if resolved == target:
            raise CustodyRecoveryError("recipient cannot be owned by the retained child")
        if resolved in visited:
            raise CustodyRecoveryError("recipient ownership chain contains a cycle")
        visited.add(resolved)
        current = tracking.load_record(owner_path)
        current_config = execution_spaces.project_record_config(current)
    raise CustodyRecoveryError("recipient ownership chain exceeds maximum depth")


def _prove_recipient(
    ref: ClaimRef, path: Path, child: _Subject, *, parent_ref: str, child_canonical: str,
    check_journals: bool = True, journal_dirs: set[Path] | None = None,
    journal_stamps: dict[Path, _JournalStamp] | None = None,
) -> tuple[_Subject, ResourceClaim | None]:
    recipient = _subject(ref, path, "recipient")
    record = recipient.record
    if ref.machine != record.execution_machine:
        raise CustodyRecoveryError("recipient machine does not match its current execution space")
    if record.status != "active" or record.pair_role == "knowledge":
        raise CustodyRecoveryError("recipient must be an active worktree and not a knowledge sibling")
    checkout_relocation_state.require_idle(path)
    record_reporting.require_current_subject(record, recipient.config)
    execution_spaces.require_current_execution_space(recipient.config)
    if not execution_spaces.require_owner_identity(record.execution_machine, recipient.config):
        raise CustodyRecoveryError("recipient belongs to another execution space")
    if not retained_checkout.is_local(record, recipient.config):
        raise CustodyRecoveryError("recipient has no proven local checkout ownership")
    if record.receiving_allocation_present:
        if journal_dirs is not None:
            journal_dirs.add(path.parent)
        if check_journals:
            _check_journal(
                path.parent, journal_stamps,
                lambda: receiving_allocation.require_record(record, recipient.config, local_record=True),
            )
    elif record.owner_ref and record.creation_nonce:
        if journal_dirs is not None:
            journal_dirs.add(path.parent)
        if check_journals:
            def _check_recipient_orphan() -> None:
                if receiving_allocation.orphan_retains_receiving_operation(record, path.parent):
                    raise CustodyRecoveryError("recipient retains unrecovered receiving allocation metadata")
            _check_journal(path.parent, journal_stamps, _check_recipient_orphan)
    if record.owner_ref:
        _reject_ownership_cycle(
            record, recipient.config, child.path,
            check_journals=check_journals, journal_dirs=journal_dirs,
            journal_stamps=journal_stamps,
        )
    if not tracking_lookup.local_receiving_subjects(child.record, record):
        raise CustodyRecoveryError("recipient and child do not share a proven local execution space")
    if any(claim.metadata_opaque for claim in record.resources):
        raise CustodyRecoveryError("recipient has opaque claim metadata")
    existing = _matching_claims(record, child.record)
    resumed_claim: ResourceClaim | None = None
    if len(existing) == 1:
        candidate = existing[0]
        if (
            candidate.kind == "worktree" and candidate.state == "active"
            and candidate.ref == child_canonical
            and candidate.note == _recovery_claim_note(parent_ref)
            and not candidate.metadata_opaque and not candidate.has_producer
            and not candidate.handoff_bundle
        ):
            resumed_claim = candidate
        else:
            raise CustodyRecoveryError("recipient already has a claim targeting the child")
    elif len(existing) > 1:
        raise CustodyRecoveryError("recipient already has a claim targeting the child")
    return recipient, resumed_claim


def _prove_records(
    child_ref: str, recipient_ref: str, *,
    check_journals: bool = True, journal_dirs: set[Path] | None = None,
    journal_stamps: dict[Path, _JournalStamp] | None = None,
) -> _Proof:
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
    if journal_dirs is not None:
        journal_dirs.add(child_path.parent)
    if check_journals:
        def _check_child_orphan() -> None:
            if receiving_allocation.orphan_retains_receiving_operation(
                subject.record, child_path.parent,
            ):
                raise CustodyRecoveryError("child has a retained receiving allocation")
        _check_journal(child_path.parent, journal_stamps, _check_child_orphan)
    canonical_child = format_claim_ref(
        subject.record.execution_machine, subject.record.repo, subject.record.worktree_id,
    )
    _check_pending_intent(
        child_path, subject.record,
        canonical_child=canonical_child, parent_ref=parent_ref, recipient_ref=recipient_ref,
    )
    receiver, resumed_claim = _prove_recipient(
        recipient, recipient_path, subject, parent_ref=parent_ref, child_canonical=canonical_child,
        check_journals=check_journals, journal_dirs=journal_dirs,
        journal_stamps=journal_stamps,
    )
    return _Proof(
        subject, parent, receiver, owner, canonical_child, parent_ref, recipient_ref, edge,
        resumed_claim=resumed_claim,
    )


def _verify_inactivity(proof: _Proof) -> None:
    """Run blocking mux/session liveness checks outside shared record locks."""
    parent = proof.parent.record
    live = sessions.verify_worktree_active(parent, strict=True)
    if not live.probes_ok or live.active or live.mux_live or finalize._has_live_session(parent):
        raise CustodyRecoveryError("original parent has live sessions or its inactivity could not be verified")
    child = proof.child.record
    session_ids: set[str | None] = {getattr(child, "parent_session", None), proof.owner.session}
    for relation in child.controllers:
        if relation.state != "active":
            continue
        controller = parse_claim_ref(relation.controller_ref or "")
        if controller is not None and controller.session is not None:
            if not _safe_component(controller.session):
                raise CustodyRecoveryError("active controller relation has an invalid session identifier")
            session_ids.add(controller.session)
        session_ids.add(relation.controller_session_id)
    for session_id in sorted(filter(None, session_ids)):
        state = session_liveness.session_liveness(session_id)
        if state == "live":
            raise CustodyRecoveryError("a controlling parent session is still live")
        if state != "dead":
            raise CustodyRecoveryError(
                f"controlling parent session {session_id} cannot be proven inactive"
            )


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
        proof = _prove_records(child_ref, recipient_ref)
        _verify_inactivity(proof)
        return _result(proof)
    raise AssertionError("custody proof did not return")


def _require_ready(config: cfg.Config) -> None:
    readiness = state_root_mod.coordination_readiness(config)
    if not readiness.ready:
        raise CustodyRecoveryError(readiness.error or readiness.code)


def _transfer(proof: _Proof) -> ResourceClaim:
    child, recipient = proof.child.record, proof.recipient.record
    intent_path = _intent_path(proof.child.path, child.worktree_id)
    child.owner_ref = proof.recipient_ref
    for relation in child.controllers:
        # Proof has already ruled out any other active controller.
        if relation.state == "active" and relation.source == "owner-ref":
            end_controller_relation(
                child, controller_ref=relation.controller_ref, save=False,
            )
    if proof.resumed_claim is not None:
        # Complete an interrupted transfer whose recipient claim was already saved.
        tracking.save_record(child, proof.child.path)
        intent_path.unlink(missing_ok=True)
        return proof.resumed_claim
    tracking._atomic_write(intent_path, json.dumps({
        "version": 1,
        "child_ref": proof.child_ref,
        "child_creation_nonce": child.creation_nonce,
        "original_parent_ref": proof.parent_ref,
        "recipient_ref": proof.recipient_ref,
    }, sort_keys=True))
    claim = tracking_claims.add_resource_claim(recipient, ResourceClaim(
        kind="worktree",
        ref=proof.child_ref,
        state="active",
        created_at=tracking._now_iso(),
        note=_recovery_claim_note(proof.parent_ref),
    ), save=False)
    # Publish the obligation before redirecting the child; roll back recipient if child save fails.
    try:
        tracking.save_record(recipient, proof.recipient.path)
    except Exception:
        intent_path.unlink(missing_ok=True)
        raise
    try:
        tracking.save_record(child, proof.child.path)
    except Exception:
        tracking._atomic_write(proof.recipient.path, proof.recipient.observed.decode("utf-8"))
        record_cache.clear()
        intent_path.unlink(missing_ok=True)
        raise
    intent_path.unlink(missing_ok=True)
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
    journal_dirs: set[Path] = set()
    journal_stamps: dict[Path, _JournalStamp] = {}
    initial = _prove_records(
        child_ref, recipient_ref, check_journals=True,
        journal_dirs=journal_dirs, journal_stamps=journal_stamps,
    )
    _verify_inactivity(initial)
    _require_ready(initial.recipient.config)
    observed = {subject.path: subject.observed for subject in (initial.child, initial.parent, initial.recipient)}
    with ExitStack() as locks:
        for path in sorted(observed, key=Path.resolve):
            locks.enter_context(tracking._RecordLock(path, require_sidecar=True))
        _check_snapshots(initial, observed)
        rechecked_dirs: set[Path] = set()
        proof = _prove_records(
            child_ref, recipient_ref, check_journals=False, journal_dirs=rechecked_dirs,
        )
        _check_snapshots(proof, observed)
        if (
            proof.recipient.config != initial.recipient.config
            or not rechecked_dirs.issubset(journal_stamps)
            or any(_journal_stamp(directory) != stamp for directory, stamp in journal_stamps.items())
        ):
            raise CustodyRecoveryError(_CHANGED)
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
    selected = claims_selectors.worktree_id(args, operation="recover-custody")
    if selected:
        project = cfg.project_name()
        if not _safe_component(selected):
            raise CustodyRecoveryError("recipient --worktree-id must be a single safe worktree ID")
        path = _record_path(ClaimRef(project=project, worktree_id=selected))
        _read(path, "recipient")
        record = tracking.load_record(path)
        return format_claim_ref(record.execution_machine, project, selected)
    config = cfg.load_config()
    tracked = worktree_identity.tracked_invocation_record(
        Path.cwd(), project=config.repo_name, anchor=Path(config.default_repo.anchor),
    )
    if tracked is None:
        raise CustodyRecoveryError(
            "current directory is not a tracked worktree; pass --worktree-id or --owner-ref"
        )
    return format_claim_ref(tracked.execution_machine, tracked.repo, tracked.worktree_id)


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
